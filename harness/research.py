"""Host CLI for a registered, sealed Astra study. One scheduled stage per step."""

import argparse
import contextlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import traceback

from bench import run
from harness import audit, batch as dispatcher, codex_quota, identity, preflight, resume, slots, smoke
from harness import research_compare as analysis, research_data as data, research_outer as outer
from harness import research_generator as generator, research_probe, research_stream, research_snapshot as trees
from harness.common import ROOT, assignments, dump, fingerprint, host_config, load_config, read
from harness.research_runtime import CONFIG, REFERENCES, digest, environment

BATCH = CONFIG / "batch.json"
PRIVATE = Path("/var/tmp/aig-lab")


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def sha(path):
    return run.digest(path.read_bytes())


def conditions(index, plan, panels=None):
    order = ([k for block in panels["rounds"] for k in block["development"]]
             if panels else list(index["development"]))
    cfg, profile = load_config(BATCH, research_order=order)
    preflight.check_interpreter(cfg)
    for k in ("development_cases", "heldout_cases", "heldout_families", "outer_seconds", "iterations", "repeats"):
        require(type(plan[k]) is int and plan[k] > 0, "invalid study size")
    if panels is None:
        require(len(index["development"]) == plan["development_cases"]
                and len(index["heldout"]) == plan["heldout_cases"]
                and len({v["family"] for v in index["heldout"].values()}) == plan["heldout_families"],
                "partition does not meet registered sample size")
    if "stream" not in plan:
        require(plan["schedule"] == ["development", "heldout"]
                and plan["stop"] == "planned-iterations-or-no-approved-change", "unsupported study policy")
    require(plan["compaction"] == "codex-native"
            and plan["selection"] == "last-approved-without-human-solution-ancestry"
            and plan["exposure"] == "all-completed-development-batches", "unsupported study policy")
    return host_config(cfg), profile


def pinned(cfg):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(ROOT), *args], text=True).strip()

    revision = git("rev-parse", "HEAD")
    require(not git("status", "--porcelain"), "dirty checkout")
    git("merge-base", "--is-ancestor", revision, "origin/main")
    version = subprocess.check_output(["codex", "--version"], text=True,
                                      timeout=cfg["preflight_seconds"]).strip()
    return dict(revision=revision, source=fingerprint(BATCH, cfg), codex=version,
                host=cfg["host"], cpusets=cfg["cpusets"], python=sys.version)


def study_plan(stream):
    plan = read(CONFIG / "plan.json")
    if stream:
        return research_stream.configure(plan, read(CONFIG / "stream.json"), read(BATCH)["duration"])
    return plan


def register(root, manifest, image_manifest, custody, *, stream=False, generated=False):
    plan = study_plan(stream)
    require(custody.strip(), "identify the host operator")
    if generated:
        require(stream, "generation requires stream mode")
        root.mkdir(mode=0o700)
        panels, spec = generator.layout(plan, read(manifest), PRIVATE / ".research-exposures.json")
        index = None
        plan["line"] = spec["settings"]["line"]
        cfg, profile = conditions(index, plan, panels)
    else:
        index = data.prepare(root, manifest, read(BATCH)["depth"])
        cfg, profile = conditions(index, plan)
    pin = pinned(cfg)
    require(not (root / "history.json").exists(), "study already registered")
    slots.check_topology(profile, cfg["cpusets"])
    base = cfg["image"]["config_digest"]
    docker = ["docker", "--config", str(root / ".docker"), "--host", run.docker_endpoint()]
    actual = identity.verify_image(docker, cfg["image"])
    require(set(preflight.manifest_ids(read(image_manifest))) <= set(cfg["image"]["daemon_ids"]),
            "unexpected tool manifest")
    shutil.copyfile(image_manifest, root / "image.json")
    shutil.copyfile(manifest, root / "manifest.json")
    start = trees.freeze(CONFIG / "start", root / "store", base, plan["workspace"])
    reg = dict(plan=plan, index=index, pin=pin, base=base, actual=actual, start=start, custodian=custody,
               image_sha256=sha(root / "image.json"), manifest_sha256=sha(root / "manifest.json"),
               outer_budget=plan["outer_seconds"] * plan["iterations"], weights_verified=False)
    if generated:
        reg.update(generator=spec, panels=panels)
    if stream:
        if not generated:
            reg["panels"] = research_stream.partitions(index, plan)
        reg["inner_budget"] = cfg["duration"] * (plan["development_cases"] + 2 * plan["heldout_cases"])
    else:
        reg["seconds_per_evaluation"] = sum(map(len, index.values())) * cfg["duration"] * plan["repeats"]
    reg["fixed"] = digest(reg)
    if not generated:
        data.reserve(PRIVATE / ".research-exposures.json", root.name, index["heldout"], index["development"],
                     fresh=stream)
    dump(root / "registration.json", reg)
    dump(root / "history.json", dict(fixed=reg["fixed"], snapshots=[start], stages=[], reviews=[], ended=False))


def validate(root):
    reg = read(root / "registration.json")
    h = read(root / "history.json")
    generated = "generator" in reg
    expected = study_plan("panels" in reg)
    if generated:
        expected["line"] = generator.settings()["line"]
    cfg, profile = conditions(reg["index"], reg["plan"], reg["panels"] if generated else None)
    require(reg["fixed"] == digest({k: v for k, v in reg.items() if k != "fixed"}) == h["fixed"]
            and reg["pin"] == pinned(cfg) and reg["plan"] == expected
            and sha(root / "manifest.json") == reg["manifest_sha256"]
            and sha(root / "image.json") == reg["image_sha256"]
            and h["snapshots"][0] == reg["start"], "changed study registration")
    for snap in h["snapshots"]:
        trees.verify(root / "store", snap, reg["base"], reg["plan"]["workspace"])
    if generated:
        generator.restore(root, reg, h, schedule(reg, h))
    return reg, h, cfg, profile


def schedule(reg, history):
    """Reconstruct the registered sequence from committed reviews."""
    plan = reg["plan"]
    if "panels" in reg:
        yield from research_stream.schedule(reg, history)
        return
    for i, snap in enumerate(history["snapshots"]):
        for split in plan["schedule"]:
            for repeat in range(plan["repeats"]):
                yield dict(name=f"v{i}-{split}-{repeat}", snapshot=snap, split=split, repeat=repeat, role="inner")
        if i < plan["iterations"]:
            yield dict(name=f"v{i}-outer", snapshot=snap, split="development", repeat=None, role="outer")


def pending(reg, h):
    todo = list(schedule(reg, h))
    require([s["stage"] for s in h["stages"]] == todo[:len(h["stages"])], "out of schedule")
    if h["ended"] or len(todo) == len(h["stages"]):
        return None
    return todo[len(h["stages"])]


def partition(root, reg, stage):
    return generator.location(root, stage) if "generator" in reg else root / stage["split"]


def inputs(root, reg, stage, cfg):
    part = partition(root, reg, stage)
    folder = root / stage["name"]
    args = argparse.Namespace(inputs=part / "inputs", truth_dir=part / "truth", config=BATCH, out=folder,
                              references=part / "references.json", manifest=root / "image.json")
    plan = reg["plan"]
    spec = dict(stage, fixed=reg["fixed"], base=reg["base"], policy=plan["workspace"], system=plan["system"],
                store=str(root / "store"), line=plan["line"])
    if "generator" in reg:
        spec["draw_sha256"] = digest(read(part / "draw.json"))
    seconds = plan["outer_seconds"] if stage["role"] == "outer" else cfg["duration"]
    cfg = dict(cfg, role=stage["role"], research=spec, duration=seconds,
               order=stage.get("order", list(reg["index"][stage["split"]])),
               environment=environment(stage["role"], seconds, cfg["children"]))
    return args, cfg


def check_inputs(root, reg, stage, batch):
    rows = list(map(json.loads, (root / "cases.jsonl").read_text().splitlines()))
    keys = reg["index"][stage["split"]]
    require(batch["order"] == [r["id"] for r in rows] == stage.get("order", list(keys)), "changed evaluation list")
    locked = keys if "generator" in reg else {c["id"]: c for c in read(root.parent / "manifest.json")["cases"]}
    for row in rows:
        key = row["id"]
        require(row["artifacts"] == locked[key]["artifacts"] and row["truth_sha256"] == keys[key]["truth"]
                and row["references"] == {str(batch["depth"]): keys[key]["reference"]}, "input drift")


def prepare(root, reg, h, cfg, profile):
    stage = pending(reg, h)
    require(stage and "ready" not in h and not (root / "analysis-lock.json").exists(),
            "no pending preflight")
    if "generator" in reg:
        with slots.batch_lock(PRIVATE / "research-exposures", "register"):
            generator.ensure(root, reg, h, stage, cfg)
    args, cfg = inputs(root, reg, stage, cfg)
    folder = args.out
    if folder.exists():
        require(not (folder / "progress.json").exists() and not (folder / "codex-quota.jsonl").exists(),
                "cannot repeat a dispatched stage")
        old = Path(tempfile.mkdtemp(dir=root, prefix="incomplete-"))
        folder.rename(old / "unfinished-preflight")
    folder.mkdir(mode=0o700)
    if stage["role"] == "outer":
        dev = [root / v["stage"]["name"] for v in h["stages"]
               if v["stage"]["role"] == "inner" and v["stage"]["split"] == "development"]
        for d in dev:
            prior = next(s for s in h["stages"] if s["stage"]["name"] == d.name)
            require(sha(d / "usage.json") == prior["usage"]
                    and all(sha(d / k / "run.json") == v for k, v in prior["runs"].items())
                    and audit.audit(d, partition(root, reg, prior["stage"]) / "truth") == read(d / "usage.json"),
                    "changed dev records")
        delivery = folder / "development"
        listing = data.handoff(delivery, dev)
        dump(folder / "exposure.json", listing)
        cfg["research"].update(development_sha256=trees.content_hash(delivery, reg["plan"]["workspace"]),
                               exposure_sha256=sha(folder / "exposure.json"))
    batch, records = preflight.freeze(args, cfg, folder)
    check_inputs(folder, reg, stage, batch)
    require(batch["identity"] == reg["actual"], "image drift")
    references = REFERENCES
    if "generator" in reg:
        references = [*references, "docs/families.md#astra-自動題流",
                      "docs/protocol.md#連續新題的凍結與執行順序"]
    batch.update(mode=stage["split"], references=references)
    if stage["role"] == "inner":
        batch["smoke"] = smoke.plan(folder, batch)
    dump(folder / "batch.json", batch)
    checks = preflight.check_image(folder, batch, records, profile)
    checks["workspace"] = research_probe.check(folder, batch, profile)
    checks["batch"] = sha(folder / "batch.json")
    dump(folder / "checks.json", checks)
    h["ready"] = sha(folder / "checks.json")
    dump(root / "history.json", h)


def verify_stage(root, reg, cfg, stage, lock):
    args, expected = inputs(root, reg, stage, cfg)
    folder = args.out
    batch = read(folder / "batch.json")
    checks = read(folder / "checks.json")
    if stage["role"] == "outer":
        expected["research"].update(
            development_sha256=trees.content_hash(folder / "development", reg["plan"]["workspace"]),
            exposure_sha256=sha(folder / "exposure.json"))
    require(sha(folder / "checks.json") == lock and sha(folder / "batch.json") == checks["batch"]
            and checks["workspace"]["snapshot"] == stage["snapshot"]
            and batch["cases_sha256"] == sha(folder / "cases.jsonl")
            and batch["identity"] == reg["actual"] and batch["source"] == reg["pin"]["source"]
            and batch["clients"]["codex"] == reg["pin"]["codex"]
            and batch["harness_commit"] == reg["pin"]["revision"]
            and all(batch[k] == v for k, v in expected.items()), "changed preflight")
    check_inputs(folder, reg, stage, batch)
    return folder, batch


def cost(folder, batch, rows):
    quota = [json.loads(s) for s in (folder / "codex-quota.jsonl").read_text().splitlines()]
    before, after = (q.get("primary", {}) for q in (quota[0], quota[-1]))
    points = None
    if (len(quota) >= 2 and before.get("resetsAt") and before["resetsAt"] == after.get("resetsAt")
            and after["usedPercent"] >= before["usedPercent"]):
        points = after["usedPercent"] - before["usedPercent"]
    total = all(r["token_status"] == "complete" for r in rows)
    cpu = []
    for r in rows:
        if batch["role"] == "outer":
            cpu.append(r["cpu_seconds"])
        else:
            rec = read(folder / r["label"] / "run.json")
            cpu.append((rec["cgroup"]["usage_usec"] - rec["cgroup_start"]["usage_usec"]) / 1e6)
    return dict(snapshot=batch["research"]["snapshot"], role=batch["role"],
                budget_seconds=batch["duration"] * len(rows), seconds=sum(r["seconds"] for r in rows),
                cpu_seconds=sum(cpu), gpu_seconds=None, subscription_points=points,
                total_tokens=sum(r["total"] for r in rows) if total else None,
                reasoning_tokens=sum(r["reasoning"] for r in rows)
                if total and all(r.get("reasoning") is not None for r in rows) else None,
                human_seconds=None)


def step(root, reg, h, cfg):
    stage = pending(reg, h)
    require(stage and "ready" in h, "run prepare before dispatch")
    folder, batch = verify_stage(root, reg, cfg, stage, h["ready"])
    require(os.sched_getaffinity(0) == slots._cores(batch["cpusets"][0]), "wrong dispatcher affinity")
    slots.check_topology(read(ROOT / batch["resources"]), batch["cpusets"])
    result = dict(stage=stage, checks=h["ready"])
    require(not (root / "analysis-lock.json").exists(), "sealed study is closed")
    if stage["role"] == "inner":
        truth = partition(root, reg, stage) / "truth"
        with slots.batch_lock(folder, "workers"):
            done = resume.set_aside(folder, batch, sha(folder / "batch.json")) if (folder / "progress.json").exists() else {}
        if dispatcher.dispatch(folder, batch, truth, done) == "quota_review":
            return os.EX_TEMPFAIL
        codex_quota.record(folder, batch)
        rows = audit.audit(folder, truth)
        require(audit.export(folder, rows) == 0 and len(rows) == len(assignments(batch)),
                "incomplete inner audit")
        result["usage"] = sha(folder / "usage.json")
        result["runs"] = {r["label"]: sha(folder / r["label"] / "run.json") for r in rows}
    else:
        if (folder / "run").exists():
            # Recover a crash between archive and journal commit without another model turn.
            record = folder / "run/run.json"
            require(record.is_file() and read(record).get("stop_class") in ("auto", "timeout"),
                    "interrupted outer attempt requires a custodian ruling")
            row = outer.audit(folder / "run", batch)
        else:
            if not codex_quota.record(folder, batch):
                return os.EX_TEMPFAIL
            dump(folder / "progress.json", dict(halted=False))
            try:
                row = outer.execute(folder / "run", batch, folder / "development", folder / "candidate")
            finally:
                codex_quota.record(folder, batch)
        result["delivery"] = row["candidate_sha256"]
        result["evidence"] = sha(folder / "run/run.json")
        rows = [row]
    result["cost"] = cost(folder, batch, rows)
    if stage["role"] == "outer":
        dump(folder / "proposal.json", dict(parent=stage["snapshot"], candidate_sha256=result["delivery"],
             development_sha256=batch["research"]["development_sha256"], cost=result["cost"],
             delivery_error=rows[0].get("delivery_error")))
    result["quota"] = sha(folder / "codex-quota.jsonl")
    h["stages"].append(result)
    del h["ready"]
    dump(root / "history.json", h)


def failed_outer(folder, batch, rationale):
    """A failed or interrupted outer attempt still consumes its one allocation."""
    path = folder / "run/run.json"
    require((folder / "run").is_dir() and rationale.strip(), "no interrupted outer attempt")
    record = read(path) if path.exists() else {}
    require(not path.exists() or (record["stop_class"] == "infrastructure_error"
            and record["infrastructure_errors"]), "cannot cancel a completed outer run")
    return dict(evidence=sha(path) if path.exists() else None, incident=rationale, delivery=None,
                cost=dict(snapshot=batch["research"]["snapshot"], role="outer",
                          budget_seconds=batch["duration"], seconds=record.get("elapsed"),
                          cpu_seconds=None, gpu_seconds=None, total_tokens=None, reasoning_tokens=None,
                          human_seconds=None, subscription_points=None))


def close_failed_outer(root, reg, h, cfg, rationale):
    stage = pending(reg, h)
    require(stage and stage["role"] == "outer" and "ready" in h, "not an outer stage")
    folder, batch = verify_stage(root, reg, cfg, stage, h["ready"])
    with slots.reserve(read(ROOT / batch["resources"]), batch["cpusets"][0]):
        failed = failed_outer(folder, batch, rationale)
    h["stages"].append(dict(stage=stage, checks=h.pop("ready"), quota=sha(folder / "codex-quota.jsonl"), **failed))
    h["reviews"].append(dict(parent=stage["snapshot"], snapshot=stage["snapshot"], action="infrastructure_error",
                             reviewer=reg["custodian"], rationale=rationale, human_solution=False))
    h["ended"] = True
    dump(root / "history.json", h)


def review(root, reg, h, decision):
    awaiting = sum(r["stage"]["role"] == "outer" for r in h["stages"]) == len(h["reviews"]) + 1
    require(h["stages"] and not h["ended"] and awaiting,
            "no outstanding review")
    result = h["stages"][-1]
    stage = result["stage"]
    require(stage["role"] == "outer" and stage["snapshot"] == h["snapshots"][-1], "not a proposal")
    require(not (root / "analysis-lock.json").exists(), "review phase closed")
    require(decision["action"] in ("approve", "reject")
            and type(decision["human_solution"]) is bool
            and type(decision["human_seconds"]) is int and decision["human_seconds"] >= 0
            and decision["rationale"].strip() and decision["reviewer"].strip()
            and ("generator" in reg or decision["reviewer"] != reg["custodian"])
            and decision["candidate_sha256"] == result["delivery"], "invalid decision")
    folder = root / stage["name"]
    require(result["evidence"] == sha(folder / "run/run.json"), "changed proposal provenance")
    previous = stage["snapshot"]
    new = previous
    policy = reg["plan"]["workspace"]
    if decision["action"] == "approve":
        require(all(decision[k] is True for k in ("isolated", "reproducible", "correct", "no_leakage")),
                "review incomplete")
        require(result["delivery"] and trees.content_hash(folder / "candidate", policy) == result["delivery"],
                "proposal changed")
        new = trees.freeze(folder / "candidate", root / "store", reg["base"], policy)
        require(new not in h["snapshots"][:-1], "an earlier snapshot cannot be evaluated again")
    prior = trees.verify(root / "store", previous, reg["base"], policy)
    current = trees.verify(root / "store", new, reg["base"], policy)
    a, b = ({f["path"]: f for f in m["files"]} for m in (prior, current))
    changed = sorted(k for k in a.keys() | b.keys() if a.get(k) != b.get(k))
    h["reviews"].append(dict(parent=previous, snapshot=new, changed=changed, **decision))
    result["cost"]["human_seconds"] = decision["human_seconds"]
    if new != previous:
        h["snapshots"].append(new)
    elif "panels" not in reg:
        h["ended"] = True
    dump(root / "history.json", h)


def selection(reg, h):
    require(pending(reg, h) is None and "ready" not in h, "scheduled evaluations incomplete")
    lineage = [reg["start"]]
    eligible = True
    primary = None
    for verdict in h["reviews"]:
        require(verdict["parent"] == lineage[-1], "broken research ancestry")
        eligible &= not verdict["human_solution"]
        if verdict["snapshot"] != lineage[-1]:
            require(verdict["action"] == "approve", "unapproved snapshot")
            lineage.append(verdict["snapshot"])
            if eligible:
                primary = lineage[-1]
    require(len(lineage) <= reg["plan"]["iterations"] + 1
            and lineage == h["snapshots"] and len(h["reviews"]) <= reg["plan"]["iterations"]
            and len(h["reviews"]) == sum(v["stage"]["role"] == "outer" for v in h["stages"])
            and (len(h["reviews"]) == reg["plan"]["iterations"] or h["ended"])
            and (not h["ended"] or (h["reviews"] and h["reviews"][-1]["parent"] == h["reviews"][-1]["snapshot"])),
            "research not closed")
    return primary


def lock(root, reg, h, leaks):
    primary = selection(reg, h)
    families = {r["family"] for r in reg["index"]["heldout"].values()}
    require(isinstance(leaks, dict) and set(leaks) <= families
            and all(isinstance(v, str) and v.strip() for v in leaks.values()), "invalid exposure disclosure")
    require(not (root / "analysis-lock.json").exists(), "analysis already locked")
    record = dict(history=digest(h), origin=reg["start"], primary=primary, leaks=leaks, snapshots=h["snapshots"])
    dump(root / "analysis-lock.json", record)
    dump(root / "analysis-lock-digest.json", digest(record))


def report(root, reg, h, cfg):
    locked = read(root / "analysis-lock.json")
    require(digest(locked) == read(root / "analysis-lock-digest.json"), "analysis list changed")
    require(locked["history"] == digest(h) and locked["primary"] == selection(reg, h), "selection changed")
    require(locked["snapshots"] == h["snapshots"] and locked["origin"] == reg["start"], "analysis changed")
    groups = {s: [] for s in h["snapshots"]}
    costs = []
    for result in h["stages"]:
        stage = result["stage"]
        folder, batch = verify_stage(root, reg, cfg, stage, result["checks"])
        require(sha(folder / "codex-quota.jsonl") == result["quota"], "changed quota evidence")
        if "incident" in result:
            require(stage["role"] == "outer" and result is h["stages"][-1], "invalid terminal incident")
            failed = failed_outer(folder, batch, result["incident"])
            require(all(result[k] == v for k, v in failed.items()), "changed outer incident")
            costs.append(failed["cost"])
            continue
        if stage["role"] == "outer":
            require(sha(folder / "run/run.json") == result["evidence"], "changed outer evidence")
            rows = [outer.audit(folder / "run", batch)]
            require(rows[0]["candidate_sha256"] == result["delivery"], "changed outer delivery")
        else:
            rows = audit.audit(folder, partition(root, reg, stage) / "truth")
            require(result["runs"] == {r["label"]: sha(folder / r["label"] / "run.json") for r in rows}
                    and result["usage"] == sha(folder / "usage.json") and rows == read(folder / "usage.json")
                    and len(rows) == len(assignments(batch)) and all(r["state"] == "verified" for r in rows),
                    "changed inner audit")
            if stage["split"] == "heldout":
                for r in rows:
                    key = r["case"]
                    source = reg["index"]["heldout"][key]
                    groups[stage["snapshot"]].append(dict(
                        snapshot=stage["snapshot"], fixed=reg["fixed"], base=reg["base"], case=key,
                        family=source["family"], truth=source["truth"], task=r["task_sha256"],
                        reference=source["reference"], depth=batch["depth"], repeat=stage["repeat"],
                        passed=r["passed"], ands=r.get("ands"), seconds=r["seconds"],
                        state=r["state"], split=stage["split"]))
        measured = cost(folder, batch, rows)
        measured["human_seconds"] = result["cost"]["human_seconds"]
        require(measured == result["cost"], "cost evidence changed")
        costs.append(measured)
    names = h["snapshots"]
    excluded = set(locked["leaks"])
    primary = locked["primary"]
    if "panels" in reg:
        comparison, evaluations = research_stream.comparisons(h["stages"], groups, excluded)
        require(not comparison or comparison["right"] == primary, "wrong final snapshot")
        require(h["ended"] or not primary or comparison, "missing final comparison")
        comparisons = dict(primary=comparison, evaluations=evaluations)
    else:
        comparisons = dict(
            primary=analysis.compare(groups[names[0]], groups[primary], excluded) if primary else None,
            adjacent=[analysis.compare(groups[a], groups[b], excluded) for a, b in zip(names, names[1:])])
    result = dict(selection=locked, costs=analysis.summarize_costs(costs),
                  heldout={s: [r for r in rows if r["family"] not in excluded] for s, rows in groups.items()},
                  **comparisons,
                  reviews=h["reviews"], weights_verified=reg["weights_verified"])
    path = root / "results.json"
    if path.exists():
        require(read(path) == result, "report differs from prior replay")
    else:
        dump(path, result)
    return result


def command(args):
    root = args.root
    require(root.parent == PRIVATE and root.resolve() == root and root.name.isascii()
            and all(c.isalnum() or c in "-_" for c in root.name), "use a direct private study directory")
    if args.action == "generate":
        args.manifest, args.custodian, args.stream = args.exposure, str(os.getuid()), True
    if args.action in ("register", "generate"):
        for path in (args.manifest, args.image_manifest):
            require(path.resolve().is_relative_to(PRIVATE), "private inputs required")
        with slots.batch_lock(root, "dispatch"), slots.batch_lock(PRIVATE / "research-exposures", "register"):
            require(not root.exists(), "study already registered")
            with tempfile.TemporaryDirectory(dir=PRIVATE) as staging:
                target = Path(staging) / root.name
                register(target, args.manifest, args.image_manifest, args.custodian,
                         stream=getattr(args, "stream", False), generated=args.action == "generate")
                target.rename(root)
        return
    require(root.stat().st_uid == os.getuid() and not root.stat().st_mode & 0o077, "private operator access required")
    with slots.batch_lock(root, "dispatch"):
        reg, h, cfg, profile = validate(root)
        if args.action == "prepare":
            prepare(root, reg, h, cfg, profile)
        elif args.action == "step":
            return step(root, reg, h, cfg)
        elif args.action == "close-failed-outer":
            close_failed_outer(root, reg, h, cfg, args.rationale)
        elif args.action == "review":
            review(root, reg, h, read(args.decision))
        elif args.action == "lock":
            lock(root, reg, h, read(args.disclosures))
        elif args.action == "report":
            report(root, reg, h, cfg)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    commands = parser.add_subparsers(dest="action", required=True)
    gen = commands.add_parser("generate", help="register post-freeze draws under the current host account")
    gen.add_argument("--exposure", type=Path, required=True)
    gen.add_argument("--image-manifest", type=Path, required=True)
    reg = commands.add_parser("register")
    reg.add_argument("--stream", action="store_true", help="register disjoint rounds from stream.json")
    reg.add_argument("--manifest", type=Path, required=True)
    reg.add_argument("--image-manifest", type=Path, required=True)
    reg.add_argument("--custodian", required=True)
    commands.add_parser("prepare")
    commands.add_parser("step")
    commands.add_parser("close-failed-outer").add_argument("--rationale", required=True)
    commands.add_parser("review").add_argument("--decision", type=Path, required=True)
    commands.add_parser("lock").add_argument("--disclosures", type=Path, required=True)
    commands.add_parser("report")
    args = parser.parse_args()
    os.umask(0o077)
    # Even failed validation and replay can disclose a held-out task or score.
    with tempfile.NamedTemporaryFile(dir=PRIVATE, mode="w+", delete=False) as log:
        with contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
            try:
                status = command(args)
            except Exception:
                traceback.print_exc()
                status = 1
    if args.root.parent == PRIVATE and args.root.resolve() == args.root and args.root.is_dir() and (
            args.root.stat().st_uid == os.getuid() and not args.root.stat().st_mode & 0o077):
        Path(log.name).rename(args.root / Path(log.name).name)
    print({None: "Stage complete", os.EX_TEMPFAIL: "Quota pause"}.get(status, "Stopped; inspect private operator log"))
    return status


if __name__ == "__main__":
    raise SystemExit(main())

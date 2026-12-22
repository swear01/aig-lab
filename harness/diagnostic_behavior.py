"""Single-slot behavior diagnosis, one independent session per cell and block."""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
import shutil
import tempfile

from harness import audit, common, preflight, research as r, research_probe, resume, slots, smoke
from harness.diagnosis import DOCS, ROOT, blocks, check_root, digest, dump, load, note, read, require, sha, trees


def snapshot(root, old, reg, arm, cue):
    base, policy = reg["base"], reg["policy"]
    parent = reg["source"][arm]["snapshot"]
    trees.verify(old / "store", parent, base, policy)
    settings = reg["plan"]["behavior"]
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        src = Path(tmp) / "src"
        shutil.copytree(old / "store" / parent / "files", src)
        file = src / settings["note"]
        with file.open("xb") as stream:
            stream.write(note(settings, cue))
        file.chmod(0o644)
        return trees.freeze(src, root / "store", base, policy)


def context(root, old, reg):
    check_root(old)
    locked = read(old / "analysis-lock.json")
    history = read(old / "history.json")
    require(digest(locked) == reg["old_lock"] and locked["history"] == digest(history), "changed source lock")
    stage, = [x["stage"] for x in history["stages"] if x["stage"]["name"] == reg["plan"]["source_panel"]+"-origin"]
    part = r.generator.location(old, stage)
    case = reg["case"]
    require((part / "truth" / (case+".truth")).read_bytes().rstrip(b"\n") ==
            (root / "bundle/truth").read_bytes(), "wrong function")
    settings = reg["plan"]["behavior"]
    cfg, profile = common.load_config(ROOT / settings["batch"], research_order=[case])
    cfg = common.host_config(cfg)
    preflight.check_interpreter(cfg)
    require(cfg["host"] == settings["host"] and len(cfg["cpusets"]) == 1 and
            os.sched_getaffinity(0) == slots._cores(cfg["cpusets"][0]), "wrong slot")
    require(cfg["models"]["astra"]["billing"] == "subscription" and
            cfg["depth"] == reg["plan"]["depth"] and cfg["image"] == reg["image"], "changed conditions")
    cfg["subscription_stop_percent"] = settings["subscription_stop_percent"]
    return part, cfg, profile


def config(reg, root, cfg, index, snap):
    spec = dict(snapshot=snap, fixed=digest(reg), plan_digest=digest(reg["plan"]), base=reg["base"], policy=reg["policy"],
                system=read(r.CONFIG / "plan.json")["system"], split="diagnostic", repeat=index,
                store=str(root / "store"), line=reg["plan"]["line"])
    return dict(cfg, research=spec, role="inner")


def prepare(root, old, reg, profile, part, name, spec, previous):
    folder = root / name
    if folder.exists():
        require(not (folder / "progress.json").exists() and not (folder / "codex-quota.jsonl").exists()
                and not any(folder.glob("*/run.json")), "previously dispatched")
        folder.rename(Path(tempfile.mkdtemp(dir=root)) / "partial")
    folder.mkdir()
    args = argparse.Namespace(inputs=part / "inputs", truth_dir=part / "truth", config=r.BATCH, out=folder,
                              references=part / "references.json", manifest=old / "image.json")
    if previous:
        origin = root / previous
        checks = read(origin / "checks.json")
        original = read(origin / "batch.json")
        require(checks["workspace"]["snapshot"] == spec["research"]["snapshot"]
                and checks["batch"] == sha(origin / "batch.json")
                and original["cases_sha256"] == sha(origin / "cases.jsonl")
                and all(original[k] == v for k, v in spec.items() if k != "research"), "changed preflight")
        batch = dict(original, id=name, research=spec["research"], argv=sys.argv,
                     gpu_status=slots.gpu_status(timeout=spec["gpu_query_seconds"]))
        shutil.copyfile(origin / "cases.jsonl", folder / "cases.jsonl")
        for key in batch["order"]:
            task = Path("cases") / key / "task"
            shutil.copytree(origin / task, folder / task)
        checks["covered_by"] = previous
    else:
        batch, records = preflight.freeze(args, spec, folder)
        batch.update(references=DOCS, mode="diagnostic")
        checks = preflight.check_image(folder, batch, records, profile)
        checks["workspace"] = research_probe.check(folder, batch, profile)
    require(batch["billing"]["astra"]["effective"] == "subscription", "wrong billing")
    batch["smoke"] = smoke.plan(folder, batch)
    dump(folder / "batch.json", batch)
    checks["batch"] = sha(folder / "batch.json")
    dump(folder / "checks.json", checks)
    return sha(folder / "checks.json")

def init(root, old, reg, profile, part, cfg, pin):
    record = dict(pin=pin, fixed=digest(reg), snapshots={}, probes={}, completed=[], ready={})
    seen = set()
    for i, condition in enumerate(reg["order"]):
        arm, cue = condition
        key = arm+"-"+cue
        if key in seen:
            continue
        seen.add(key)
        snap = snapshot(root, old, reg, arm, cue)
        record["snapshots"][key] = snap
        name = f"session-{i:02d}"
        spec = config(reg, root, cfg, i, snap)
        record["ready"][name] = prepare(root, old, reg, profile, part, name, spec, None)
        record["probes"][snap] = name
    require(len(record["probes"]) == len(seen), "duplicate conditions")
    dump(root / "behavior.json", record)


def projection(root, completed, total):
    reports, quota = [], []
    for row in completed:
        path = root / row["name"]
        report, = read(path / "usage.json")
        reports.append(report)
        entries = (path / "codex-quota.jsonl").read_text().splitlines()
        require(entries, "missing quota evidence")
        quota.extend(map(json.loads, entries))
    usage = {}
    for key in ("primary", "secondary"):
        if key in quota[-1]:
            first = quota[0].get(key, {})
            last = quota[-1][key]
            points = None
            if (last.get("resetsAt") and last["resetsAt"] == first.get("resetsAt")
                    and last["usedPercent"] >= first["usedPercent"]):
                points = last["usedPercent"] - first["usedPercent"]
            usage[key] = dict(current=last["usedPercent"], observed=points,
                              projected=last["usedPercent"]+points*(total/len(reports)-1)
                              if points is not None else None)
    return dict(n=len(reports), subscription=usage, **{
        k: sum(x[k] for x in reports)*total/len(reports) if all(x.get(k) is not None for x in reports)
        else None for k in ("seconds", "total", "reasoning")})


def cost_review(h, reviewed, report):
    expected = sha(report)
    require((reviewed or h.get("cost_review")) == expected, "cost review required")
    h["cost_review"] = expected


def execute(root, old, args):
    reg = load(root)
    require([list(item) for item in blocks(reg["plan"], reg["seed"])] == reg["order"], "changed block order")
    part, cfg, profile = context(root, old, reg)
    settings = reg["plan"]["behavior"]
    pin = r.pinned(cfg)
    require(pin["codex"] == reg["pin"]["codex"] and reg["pin"]["revision"] ==
            subprocess.check_output(["git", "-C", ROOT, "merge-base", reg["pin"]["revision"],
                                       pin["revision"]], text=True).strip(), "wrong diagnostic pin")
    state = root / "behavior.json"
    require(cfg["models"] == read(r.BATCH)["models"] and cfg["duration"] == read(r.BATCH)["duration"]
            and pin["python"] == reg["pin"]["python"] and pin["cpusets"] == reg["pin"]["cpusets"],
            "condition drift")
    if args.action == "prepare":
        require(not state.exists(), "already prepared")
        return init(root, old, reg, profile, part, cfg, pin)
    h = read(state)
    require(h["pin"] == pin and h["fixed"] == digest(reg), "changed registration")
    require(len(h["completed"]) <= len(reg["order"]), "invalid count")
    for i, record in enumerate(h["completed"]):
        path = root / record["name"]
        require(record["name"] == f"session-{i:02d}" and all(sha(path / k) == v
                for k,v in record["files"].items()), "prior evidence changed")
    total = len(reg["order"])
    while len(h["completed"]) < total:
        i = len(h["completed"])
        if i >= settings["review_after"]:
            estimate = projection(root, h["completed"][:settings["review_after"]], total)
            report = root / "projection.json"
            if not report.exists():
                dump(report, estimate)
                return os.EX_TEMPFAIL
            require(read(report) == estimate, "changed projection")
            cost_review(h, args.reviewed, report)
            dump(state, h)
        arm, cue = reg["order"][i]
        snap = h["snapshots"][arm+"-"+cue]
        require(snap == snapshot(root, old, reg, arm, cue), "condition drift")
        spec = config(reg, root, cfg, i, snap)
        name = f"session-{i:02d}"
        folder = root / name
        if name not in h["ready"]:
            probe = root / h["probes"][snap]
            require(sha(probe / "checks.json") == h["ready"][probe.name], "changed probe")
            h["ready"][name] = prepare(root, old, reg, profile, part, name, spec, h["probes"][snap])
            dump(state, h)
        batch = read(folder / "batch.json")
        require(h["ready"][name] == sha(folder / "checks.json")
                and read(folder / "checks.json")["batch"] == sha(folder / "batch.json")
                and sha(folder / "cases.jsonl") == batch["cases_sha256"]
                and all(batch[k] == spec[k] for k in spec) and batch["source"] == pin["source"]
                and batch["harness_commit"] == pin["revision"] and batch["clients"]["codex"] == pin["codex"]
                and batch["billing"]["astra"]["effective"] == "subscription", "changed batch")
        label, = common.assignments(batch)
        with slots.batch_lock(folder, "workers"):
            done = {}
            if (folder / "progress.json").exists():
                if (folder / label).exists():
                    stop, _ = resume.inspect_run(folder / label, batch, "astra", reg["case"], sha(folder / "batch.json"))
                    if not stop:
                        require(args.recover == name and len(list((folder/"aside").glob("*"))) <
                                settings["retry_limit"], "explicit infrastructure review required")
                done = resume.set_aside(folder, batch, sha(folder / "batch.json"))
        if r.dispatcher.dispatch(folder, batch, part / "truth", done) == "quota_review":
            return os.EX_TEMPFAIL
        r.codex_quota.record(folder, batch)
        rows = audit.audit(folder, part / "truth")
        require(len(rows) == 1 and audit.export(folder, rows) == 0, "diagnostic audit failed")
        files = ["batch.json", "checks.json", "usage.json", "codex-quota.jsonl", label+"/run.json"]
        if batch["smoke"]["first"]:
            require(read(folder / "smoke-passed.json")["batch_sha256"] == sha(folder / "batch.json"),
                    "missing first-run proof")
        h["completed"].append(dict(name=name, files={k: sha(folder / k) for k in files}))
        dump(state, h)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("action", choices=["prepare", "run"])
    parser.add_argument("--reviewed")
    parser.add_argument("--recover")
    args = parser.parse_args()
    os.umask(0o077)
    check_root(args.root)
    with slots.batch_lock(args.root, "behavior"):
        raise SystemExit(execute(args.root, args.source, args))

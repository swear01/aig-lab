"""Commit a preregistered supplement beside a depleted fleet draw. No model actions."""
import argparse
import json
import os
from pathlib import Path
import random
import re
import secrets
import shutil
import subprocess
import sys
import tempfile

OP = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(Path.cwd()))
    sys.path.insert(1, str(OP / "harness"))
    import source_xls as xls
else:
    from harness import source_xls as xls

from bench import run
from harness import diagnosis, fleet, fleet_study as study, research as r, research_generator as gen
from harness.common import dump, read
from harness.research import require, sha
from harness.research_runtime import digest


def operator():
    def git(*args):
        return subprocess.check_output(["git", "-C", OP, *args]).decode().strip()

    revision = git("rev-parse", "HEAD")
    require(r.ROOT == Path.cwd() and Path(xls.__file__).resolve() == OP / "harness/source_xls.py"
            and not git("status", "--porcelain"), "use clean operator from registered cwd")
    git("merge-base", "--is-ancestor", revision, "origin/main")
    return revision


def bind(root, reg, h, plan, stage, ledger):
    stop = read(root / "heldout-generation-stop.json")
    draw = gen.location(root, stage)
    n, k = plan["original"], plan["supplement"]
    require(reg["pin"]["revision"] == plan["controller"] == stop["revision"]
            and stop["registration"] == reg["fixed"] and stop["history"] == sha(root / "history.json")
            and stop["log_sha256"] == sha(root / "heldout-prepare-same-seed.log")
            and stop["seed_sha256"] == sha(draw.with_suffix(".seed"))
            and stop["frozen"] == [reg["start"], h["snapshots"][-1]]
            and stop["candidate"] == h["reviews"][0]["candidate_sha256"]
            and stop["observed_accepted_count"] == n and stop["evaluation_attempts"] == 0
            and stop["required"] == len(stage["order"]) == n+k == reg["fleet"]["pairs"]
            and stop["final_reserved"] == len(reg["reserve"]) == reg["fleet"]["final_reserve"]
            and len(h["reviews"]) == len(h["stages"]) == len(h["draws"]) == 1
            and len(h["finished"]) == reg["fleet"]["development"]
            and not h.get("active") and not h["errors"] and not draw.exists()
            and not (root/"analysis-lock.json").exists(), "not at the registered shortfall")
    require(set(read(ledger)[root.name + ":final"]["heldout"]) ==
            {gen.token("family", f) for f in reg["reserve"]}, "changed final reserve")
    require(sorted(sum(plan["excluded_template_groups"].values(), [])) ==
            sorted(reg["generator"]["settings"]["families"]), "incomplete exclusion list")
    return dict(operator=operator(), plan=digest(plan), fixed=reg["fixed"], stop=sha(root/"heldout-generation-stop.json"),
                ledger=sha(ledger), sources=plan["files"], host=reg["pin"]["host"], image=reg["actual"],
                profile=reg["generator"]["profile"], protocol=["proposal.md", "protocol.md", "environment.md",
                                                              "original-sources.md"])


def artifacts(folder):
    return {str(p.relative_to(folder)): sha(p) for kind in ("inputs", "truth", "graphs")
            for p in sorted((folder/kind).rglob("*")) if p.is_file()}


def replay(tmp, reg, cfg, stage, n, seed, ledger):
    full, prefix = tmp / "full", tmp / "prefix"
    full.mkdir()
    prefix.mkdir()
    try:
        gen.generate(full, reg, stage, cfg, reg["index"], ledger, seed)
    except ValueError as exc:
        if str(exc) != "exhausted distinct families for panel":
            raise
    else:
        raise ValueError("original exhaustion did not reproduce")
    short = dict(stage, order=stage["order"][:n])
    gen.generate(prefix, reg, short, cfg, reg["index"], ledger, seed)
    require(artifacts(full) == artifacts(prefix), "original replay diverged")
    draw = read(prefix/"draw.json")
    gen.load_draw(prefix, digest(draw), short, reg["fixed"])
    return prefix, digest(artifacts(full))


def candidates(tmp, src, plan, reg, cfg):
    g = reg["generator"]["settings"]
    image = reg["actual"]["daemon_id"]
    slot, = cfg["cpusets"]
    profile = read(r.ROOT / g["reference_resources"])
    require(digest(profile) == reg["generator"]["profile"] and not profile["gpus"], "profile changed")
    audit = dict(versions={}, candidates=[], slot=slot)
    docker, limits = run.local_docker(tmp, audit, image, r.ROOT / g["reference_resources"], slot)
    xls.sources(src, plan)
    with r.slots.reserve(profile, slot):
        for family, row in plan["families"].items():
            for w in row["parameters"]:
                public, rtl = xls.task(row["function"], w, cfg["depth"])
                work = tmp / family / str(w)
                truth, graph, metrics = gen.synthesize(work, public, rtl, g, docker, limits, image)
                xls.oracle(src, plan, tmp, row["function"], w, truth)
                audit["candidates"].append(dict(family=family, width=w, truth=run.digest(truth),
                                                graph=run.digest(graph), metrics=metrics, oracle=True))
    return audit

def norm(s):
    return re.sub("[^a-z0-9]", "", s.casefold())


def select(plan, seed, rows, reg, prefix, blocked, depth):
    spec = reg["generator"]
    prior = [*prefix, *reg["index"]["development"].values()]
    names = {*spec["settings"]["families"], *spec["exposure"]["families"], *reg["reserve"],
             *(v["family"] for v in prior)}
    taken = {norm(s) for s in names}
    known = set(spec["historical_truths"]) | {v["truth"] for v in prior}
    pool = sorted(plan["families"])
    by_key = {(v["family"], v["width"]): v for v in rows}
    require(len(rows) == len(by_key) == sum(len(c["parameters"]) for c in plan["families"].values()),
            "incomplete verification")
    rng = random.Random(seed)
    rng.shuffle(pool)
    selected, log = [], []
    for family in pool:
        c = plan["families"][family]
        aliases = {family, c["function"], *c["aliases"]}
        related = any(norm(a) in taken or gen.token("family", a) in blocked for a in aliases)
        widths = list(c["parameters"])
        rng.shuffle(widths)
        admitted = False
        for w in widths:
            row = by_key[family, w]
            require(row["oracle"] and row["metrics"]["equivalent"], "missing independent evidence")
            truth = row["truth"]
            if related:
                reason = "family"
            elif truth in known or gen.token("truth", truth) in blocked:
                reason = "duplicate"
            elif row["metrics"]["depth"] > depth:
                reason = "depth"
            elif admitted:
                reason = "variant"
            else:
                admitted = True
                selected.append(row)
                taken.update(map(norm, aliases))
                known.add(truth)
                reason = "admit" if len(selected) <= plan["supplement"] else "alternate"
            log.append(dict(family=family, width=w, reason=reason))
    return selected, log


def append(tmp, prefix, stage, cfg, selected, evidence):
    draw = read(prefix/"draw.json")
    refs = read(prefix/"references.json")
    remaining = stage["order"][len(draw["cases"]):]
    require(len(remaining) == len(selected), "incorrect supplement count")
    with (prefix/"inputs/cases.jsonl").open("a") as stream:
        for key, row in zip(remaining, selected, strict=True):
            folder = tmp / row["family"] / str(row["width"])
            shutil.copytree(folder/"task", prefix/"inputs/cases"/key)
            task = read(folder/"task/case.json")
            truth, graph, metrics = gen.check_reference((folder/"solver.stdout").read_bytes(), task)
            require(run.digest(truth) == row["truth"] and run.digest(graph) == row["graph"]
                    and metrics["depth"] <= cfg["depth"] and metrics["ands"] == row["metrics"]["ands"],
                    "verification changed")
            (prefix/"truth"/(key+".truth")).write_bytes(truth)
            (prefix/"graphs"/(key+".aig")).write_bytes(graph)
            record, _, _ = gen.data._case(prefix, key, cfg["depth"])
            print(json.dumps(record), file=stream)
            refs["references"][key] = {str(cfg["depth"]): metrics["ands"]}
            draw["cases"].append(dict(row, id=key, normalized=row["truth"],
                                      reference=metrics["ands"], artifacts=record["artifacts"]))
    draw["supplement"] = evidence
    refs["source"]["supplement"] = evidence["receipt"]
    dump(prefix/"draw.json", draw)
    dump(prefix/"references.json", refs)
    return digest(draw)


def validate(root, reg, stage, box, plan):
    folder = gen.location(root, stage)
    draw = read(folder/"draw.json")
    saved = read(box/"registration.json")
    receipt = read(box/"receipt.json")
    entry = draw["supplement"]
    require(sha(box/"registration.json") == read(box/"commitment.json")
            and saved["operator"] == operator() and saved["plan"] == digest(plan)
            and saved["stop"] == sha(root/"heldout-generation-stop.json")
            and entry == dict(receipt=digest(receipt), original=plan["original"], operator=saved["operator"])
            and receipt["registration"] == digest(saved) and saved["fixed"] == reg["fixed"]
            and draw["seed"] == read(folder.with_suffix(".seed"))
            and read(box/"published.json") == dict(draw=digest(draw), files=digest(artifacts(folder)),
                                                    references=sha(folder/"references.json")),
            "supplement or draw changed")
    rows = gen.load_draw(folder, digest(draw), stage, reg["fixed"])
    tail = draw["cases"][plan["original"]:]
    require(len(tail) == len(receipt["chosen"]) == plan["supplement"] and
            all(all(row[k] == v for k, v in chosen.items())
                for row, chosen in zip(tail, receipt["chosen"], strict=True)), "different supplement")
    require(len({v["family"] for v in rows.values()}) == len(rows)
            and not set(reg["reserve"]).intersection(v["family"] for v in rows.values()),
            "invalid family separation")
    return rows


def extend(root, src, reg, h, cfg, plan, box, stage, ledger, action):
    sign = bind(root, reg, h, plan, stage, ledger)
    path = box/"registration.json"
    if action == "register":
        require(not box.exists(), "supplement already registered")
        fleet.outer_check(root, h)
        fleet.pool.completed(root, reg, h, "development")
        xls.sources(src, plan)
        box.mkdir(mode=0o700)
        dump(path, dict(sign, seed=secrets.token_hex()))
        dump(box/"commitment.json", sha(path))
        print("Supplement registered. No draw or model calls.")
        return
    saved = read(path)
    require(sha(path) == read(box/"commitment.json") and saved == dict(sign, seed=saved["seed"]) and not (box/"receipt.json").exists(),
            "changed registration or already selected")
    folder = gen.location(root, stage)
    n, k = plan["original"], plan["supplement"]
    blocked = set.union(*gen.registry(ledger))
    require(all(gen.token("case", key) not in blocked and key.casefold() not in
                {x.casefold() for x in reg["generator"]["exposure"]["cases"]} for key in stage["order"]),
            "case already exposed")
    with tempfile.TemporaryDirectory(dir=box) as scratch:
        tmp = Path(scratch)
        prefix, replay_hash = replay(tmp, reg, cfg, stage, n, read(folder.with_suffix(".seed")), ledger)
        audit = candidates(tmp, src, plan, reg, cfg)
        choices, log = select(plan, saved["seed"], audit["candidates"], reg,
                              read(prefix/"draw.json")["cases"], blocked, cfg["depth"])
        receipt = dict(registration=digest(saved), replay=replay_hash, audit=audit, order=log,
                       eligible=len(choices), chosen=choices[:k] if len(choices) >= k else [])
        dump(box/"receipt.json", receipt)
        print("Verified original:", n, "eligible supplementary families:", len(choices),
              "shortfall:", max(0, k-len(choices)), flush=True)
        require(len(choices) >= k, "insufficient independent families")
        evidence = dict(receipt=digest(receipt), original=n, operator=saved["operator"])
        expected = append(tmp, prefix, stage, cfg, choices[:k], evidence)
        gen.load_draw(prefix, expected, stage, reg["fixed"])
        dump(box/"published.json", dict(draw=expected, files=digest(artifacts(prefix)),
                                        references=sha(prefix/"references.json")))
        prefix.rename(folder)
        validate(root, reg, stage, box, plan)
        print("Supplement staged. Original controller must reserve before dispatch.")


def report(root, reg, h, stage, plan, box):
    require((root/"analysis-lock.json").is_file(), "still sealed")
    fleet.report(root, reg, h)
    report = read(root/"round-report.json")
    arms = report["arms"]
    groups = {}
    for label, keys in (("original", stage["order"][:plan["original"]]),
                        ("supplement", stage["order"][plan["original"]:])):
        a, b = [[row for row in arms[arm] if row["case"] in keys] for arm in ("origin", "current")]
        require(len(a) == len(b) == len(keys) and {v["case"] for v in a} == {v["case"] for v in b} == set(keys),
                "incomplete stratum")
        groups[label] = r.analysis.compare(a, b, read(root/"analysis-lock.json")["excluded"])
    path = box/"strata.json"
    result = dict(groups=groups, report=digest(report), receipt=sha(box/"receipt.json"))
    if path.exists():
        require(read(path) == result, "stratified replay changed")
    else:
        dump(path, result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--sources", type=Path)
    parser.add_argument("action", choices=["register", "stage", "check", "report"])
    args = parser.parse_args()
    os.umask(0o077)
    root = args.root
    diagnosis.check_root(root)
    box = root/"source-supplement"
    plan = read(OP/"configs/supplement/sources.json")
    with r.slots.batch_lock(r.PRIVATE/"astra-fleet", "controller"):
        reg, h, cfg = study.load(root)
        stage = study.stage(reg, "heldout")
        if args.action in {"check", "report"}:
            rows = validate(root, reg, stage, box, plan)
            require(rows == reg["index"]["heldout"], "uncommitted draw")
            if args.action == "report":
                report(root, reg, h, stage, plan, box)
            else:
                print("Committed and verified:", len(rows))
            return
        require(args.sources is not None, "missing pinned sources")
        with r.slots.batch_lock(r.PRIVATE/"research-exposures", "register"):
            extend(root, args.sources.resolve(), reg, h, cfg, plan, box, stage,
                   r.PRIVATE/".research-exposures.json", args.action)


if __name__ == "__main__":
    main()

"""Summarize the completed paired pilot. Report aggregates only."""
from pathlib import Path
from statistics import mean
import math
import sys

from harness.common import ROOT, read
from harness.front_score import pareto, score


def summarize(folder, cfg):
    rules = read(ROOT / cfg["score"])
    menus, seeds = cfg["menus"], cfg["seeds"]
    arms = ("fixed", "search")
    batches = {(m, a): folder / f"{m}-{a}" for m in menus for a in arms}
    pins = set()
    for (m, a), path in batches.items():
        meta = read(path / "batch.json")
        config = meta["config"]
        if (meta["dirty"] or config["pilot"] != cfg or config["templates"] != menus[m]
                or config["arm"] != a or not config["charge_compile"]):
            raise ValueError(path)
        pins.add((meta["commit"], meta["image"], meta["host"], config["engine"]["commit"]))
    if len(pins) != 1:
        raise ValueError("mixed versions")

    def front(rows):
        return pareto([(r["depth"], r["ands"]) for r in rows], rules["depth_limit"])

    scores = {}
    triggered, displaced, times, charges = [], [], [], []
    for case in cfg["cases"]:
        points, hashes = {}, {}
        for (menu, arm), path in batches.items():
            root = path / case
            starts = read(root / "starts/starts.json")
            hashes[menu, arm] = {r["sha256"] for r in starts}
            if arm == "search":
                triggered.append("structure" in read(root / "starts/triggers.json").get("truth", []))
                displaced.append(len(hashes[menu, "fixed"] - hashes[menu, arm]))
            points[menu, arm, None] = front(starts)
            for seed in seeds:
                run = read(root / f"joint-{seed}/run.json")
                cpu = run["compile_cpu_seconds"]
                if (run["seed"] != seed or run["cpu"] < cfg["cpu_seconds"] - math.ceil(cpu)
                        or any(run["cgroup"]["pids.events"].values())
                        or run["cgroup"]["memory.events"]["oom"]):
                    raise ValueError(root)
                times.append((arm, cpu))
                charges.append((arm, cpu + run["cpu"]))
                points[menu, arm, seed] = front(run["front"])
        best = pareto([p for f in points.values() for p in f], rules["depth_limit"])
        if not best:
            raise ValueError("unscored case; do not apply pilot gate")
        for key, f in points.items():
            scores[case, *key] = score(f, best, rules["cap"])
    print("triggered, old graphs displaced", sum(triggered), len(triggered), sum(displaced))
    for arm in arms:
        print(arm, "mean compile, total per run", *(mean(t for a, t in rows if a == arm)
                                                     for rows in (times, charges)))
    for stage, runs in (("start", [None]), ("final", seeds)):
        diffs = []
        for m in menus:
            pairs = [[mean(scores[c, m, a, s] for s in runs) for a in arms] for c in cfg["cases"]]
            delta = [b - a for a, b in pairs]
            diffs.append(delta)
            print(stage, m, *map(mean, zip(*pairs)), "delta", mean(delta),
                  "W/L", sum(d < 0 for d in delta), sum(d > 0 for d in delta))
        pooled = list(map(mean, zip(*diffs)))
        print(stage, "pooled delta", mean(pooled), "W/L", sum(d < 0 for d in pooled), sum(d > 0 for d in pooled))


if __name__ == "__main__":
    summarize(Path(sys.argv[1]), read(Path(sys.argv[2])))

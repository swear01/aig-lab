"""Score whole Pareto fronts against one frozen virtual best front (issue #88).

    python3 -m harness.front_score best --config configs/baseline/score.json \
        --out BEST.json --runs DIR [DIR ...] [--archive PATH/virtual_best_solver.tar.gz]
    python3 -m harness.front_score score --config configs/baseline/score.json \
        --best BEST.json --runs OLD=DIR NEW=DIR[+DIR...] [...] --out REPORT.json

A method may join batches: each case of a later one replaces that whole case of the earlier ones.
DIR may also be PART:PART[:...], the parts of one batch that ran on several hosts, where no run may occur twice.
A part may name its seeds, as in PATH@101,102; then only these are read and need to be complete.

f(d) is the smallest AND count at depth <= d. Depths run from the shallowest to the deepest
point of the virtual best front B, each weighted 1/d; depth 0 is skipped. The ratio r(d) = min(f(d)/B(d), cap),
and r(d) = cap where the method has no circuit. The score is the weighted geometric mean of
r minus 1: 0 matches the virtual best, cap - 1 is the worst possible.

Every compared run must already be in BEST: a run that beats it is an error, so rebuild BEST
and score all methods again. BEST and the reports may hold private reference areas; keep both
out of the repository.
"""

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import random
from statistics import fmean, median

from harness.common import ROOT, dump, read
from harness.refs import fronts


def pareto(points, limit):
    """Nondominated [depth, ands] points within the depth limit, shallowest first."""
    front = []
    for depth, ands in sorted(points):
        if depth <= limit and (not front or ands < front[-1][1]):
            front.append([depth, ands])
    return front


def area(front, depth):
    return min((ands for level, ands in front if level <= depth), default=None)


def score(front, best, cap):
    total = weights = 0
    for depth in range(max(1, best[0][0]), best[-1][0] + 1):
        found, target = area(front, depth), area(best, depth)
        if found is not None and found < target:
            raise ValueError(f"run beats the virtual best at depth {depth}; rebuild it")
        if found == target:
            ratio = 1
        else:
            ratio = cap if not (found and target) else min(found / target, cap)
        total += math.log(ratio) / depth
        weights += 1 / depth
    return math.exp(total / weights) - 1


def join(text):
    """The runs of one batch from all its parts, PATH[@SEED,...][:...]."""
    runs = {}
    for part in text.split(":"):
        path, given, seeds = part.partition("@")
        for case, new in load(Path(path), [int(seed) for seed in seeds.split(",")] if given else None).items():
            if new.keys() & runs.setdefault(case, {}).keys():
                raise ValueError(f"a run of {case} occurs twice: {text}")
            runs[case].update(new)
    if len({frozenset(seeds) for seeds in runs.values()}) != 1:
        raise ValueError(f"the cases have different seeds: {text}")
    return runs


def load(folder, seeds=None):
    """{case: {seed: points}} from a complete relay batch or function baseline batch, or from these seeds of it."""
    record = read(folder / "batch.json")
    relay = "batch" not in record
    if record.get("refused_in") and not record.get("choice_ended"):
        raise ValueError(f"more cases may still join this batch: {folder}")
    cfg = record["config"] if relay else record["batch"]
    modes = cfg["profiles" if relay else "starts"]
    if len(modes) != 1:
        raise ValueError(f"expected one search mode per batch: {folder}")
    mode, = modes
    if any(len(set(cfg[k])) != len(cfg[k]) for k in ("cases", "seeds")):
        raise ValueError(f"repeated cases or seeds: {folder}")
    if seeds is not None and (len(set(seeds)) != len(seeds) or not set(seeds) <= set(cfg["seeds"])):
        raise ValueError(f"expected distinct seeds of the batch: {folder} {seeds}")
    # A Freehand batch split over hosts lists every case and seed, and notes which ones each start was to run.
    starts = record.get("starts", [])
    split = {(case, seed) for start in starts for case in start.get("cases") or cfg["cases"] for seed in start.get("seeds", cfg["seeds"])}
    runs = {}
    for case in cfg["cases"]:
        for seed in cfg["seeds"] if seeds is None else seeds:
            if starts and all(start.get("cases") for start in starts) and (case, seed) not in split:
                continue
            if relay:
                run = read(folder / case / f"{mode}-{seed}/run.json")
                front = run["front"]
                # A model may finish without a circuit, which scores the cap; a search always has one.
                # A run is not tried after refusals of the same case (agentq/freehand/untried.py).
                valid = (run["mode"] == mode and (front or run.get("outcome") in ("complete", "not tried"))
                         and all(g["equivalent"] for g in front))
            else:
                run = read(folder / f"{case}-{mode}-{seed}/baseline.json")
                point = run["checkpoints"][-1] if run["status"] == "complete" else {"front": []}
                front = point["front"]
                valid = (run["start"] == mode and front and point.get("stopped") != "wall"
                         and point["budget"] == run["config"]["checkpoints_cpu_seconds"][-1])
            if run["seed"] != seed or not valid:
                raise ValueError(f"incomplete, unverified or mismatched run: {folder} {case} {seed}")
            runs.setdefault(case, {})[seed] = [(g["depth"], g["ands"]) for g in front]
    return runs


def settings(path):
    cfg = read(path)
    boot = cfg["bootstrap"]
    if not (type(cfg["depth_limit"]) is int and cfg["depth_limit"] > 0 and cfg["cap"] > 1
            and boot["samples"] > 0 and 0 < boot["confidence"] < 1):
        raise ValueError("invalid score settings")
    return cfg


def virtual_best(batches, reference, limit):
    points = {}
    for runs in batches:
        for case, seeds in runs.items():
            for front in seeds.values():
                points.setdefault(case, []).extend(front)
    for case in points:
        points[case].extend(reference.get(case, []))
    return {case: pareto(front, limit) for case, front in sorted(points.items())}


def compare(old, new, boot):
    """Mean over cases of the mean paired seed difference; bootstrap seeds within each case."""
    diffs = {case: [new[case][s] - old[case][s] for s in old[case]] for case in old}
    rng = random.Random(boot["seed"])
    means = sorted(fmean(fmean(rng.choices(d, k=len(d))) for d in diffs.values())
                   for _ in range(boot["samples"]))
    tail = (1 - boot["confidence"]) / 2
    low = means[int(tail * len(means))]
    high = means[min(len(means) - 1, int((1 - tail) * len(means)))]
    return dict(cases={case: fmean(d) for case, d in diffs.items()},
                mean=fmean(fmean(d) for d in diffs.values()), interval=[low, high])


def evaluate(batches, best, cfg):
    """batches is {label: runs}; the first label is the reference every other one is paired with."""
    labels = list(batches)
    grid = {case: set(seeds) for case, seeds in batches[labels[0]].items()}
    for label, runs in batches.items():
        if {case: set(seeds) for case, seeds in runs.items()} != grid:
            raise ValueError(f"cases or seeds differ: {label}")
    if not grid.keys() <= best.keys():
        raise ValueError(f"cases missing from the virtual best: {sorted(grid.keys() - best.keys())}")
    # Depth 0 has no weight, so a case solved by wires alone cannot be scored either.
    empty = [case for case in grid if not best[case] or best[case][-1][0] == 0]
    if len(empty) == len(grid):
        raise ValueError("no case can be scored")
    scored = {label: {case: {seed: score(pareto(front, cfg["depth_limit"]), best[case], cfg["cap"])
                             for seed, front in seeds.items()}
                      for case, seeds in runs.items() if case not in empty}
              for label, runs in batches.items()}
    return dict(unscored=empty,
                methods={label: dict(mean=fmean(fmean(s.values()) for s in cases.values()),
                                     cases={case: dict(median=median(s.values()), min=min(s.values()),
                                                       max=max(s.values()), seeds=s)
                                            for case, s in cases.items()})
                         for label, cases in scored.items()},
                differences={label: compare(scored[labels[0]], scored[label], cfg["bootstrap"])
                             for label in labels[1:]})


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=("best", "score"))
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--runs", nargs="+", required=True)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--best", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    out = args.out.resolve()
    if out.is_relative_to(ROOT) or out.exists():
        parser.error("write a new file outside the repository")
    cfg = settings(args.config)
    os.umask(0o077)
    if args.action == "best":
        if args.best:
            parser.error("--best is an input of score")
        reference = fronts(args.archive) if args.archive else {}
        best = virtual_best([join(p) for p in args.runs], reference, cfg["depth_limit"])
        dump(out, dict(best=best, config=cfg, runs=args.runs, reference=bool(args.archive)))
        print(f"{len(best)} cases, sha256 {hashlib.sha256(out.read_bytes()).hexdigest()}")
        return
    if not args.best or args.archive:
        parser.error("score needs --best and no --archive")
    pairs = [item.partition("=")[::2] for item in args.runs]
    if any(not label or not path for label, path in pairs) or len(dict(pairs)) != len(pairs):
        parser.error("expected distinct LABEL=DIR runs")
    record = read(args.best)
    if record["config"] != cfg:
        parser.error("the virtual best was built with other settings")
    batches, replaced = {}, {}
    for label, paths in pairs:
        batches[label] = {}
        for path in paths.split("+"):
            runs = join(path)
            if batches[label]:
                if not runs.keys() <= batches[label].keys():
                    parser.error(f"{path} has cases that it cannot replace")
                replaced.setdefault(label, {}).update(dict.fromkeys(runs, path))
            batches[label].update(runs)
    report = evaluate(batches, record["best"], cfg)
    report.update(config=cfg, runs=dict(pairs), replaced=replaced, best_sha256=hashlib.sha256(args.best.read_bytes()).hexdigest())
    dump(out, report)
    print(json.dumps({label: round(m["mean"], 4) for label, m in report["methods"].items()}))
    for label, d in report["differences"].items():
        print(f"{label}: {d['mean']:+.4f} [{d['interval'][0]:+.4f}, {d['interval'][1]:+.4f}]",
              " ".join(f"{case} {x:+.4f}" for case, x in d["cases"].items()))
    if report["unscored"]:
        print("unscored (no qualified circuit, or depth 0 only):", " ".join(report["unscored"]))


if __name__ == "__main__":
    main()

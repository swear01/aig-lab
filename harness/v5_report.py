"""V5 (general tools and engine) against V4 (engine only), as registered in docs/protocol.md. Private outputs only.

    python3 -m harness.v5_report ROOT V4.json {pilot,final}

ROOT is the batch, with hosts.json and the references.json of V4 (V1-V3 and the common best without V4).
V4.json holds {case: {seed: [[depth, ands], ...]}} for its five seeds."""
import argparse
from collections import Counter
import json
from pathlib import Path
import random
import re
import statistics

from harness.common import dump, read
from harness.front_score import area, pareto, score
from harness.v4_report import audit

TOOLS = {"abc": r"\babc\b", "yosys": r"\byosys\b", "cadical": r"\bcadical\b", "lsils": r"lsils|mockturtle",
         "engine": r"\baig +run\b", "own program": r"\bpython3?\b|\bg\+\+"}


def closeness(front, best):
    """The IWLS style score: mean of best size / size over the depths, weighted 1/d. 1 is best."""
    total = weights = 0
    for depth in range(max(1, best[0][0]), best[-1][0] + 1):
        found, target = area(front, depth), area(best, depth)
        total += (0 if found is None else 1 if found == target else target / found) / depth
        weights += 1 / depth
    return total / weights


def compare(columns, cfg):
    """Means of per-case values with 95% intervals from resampling cases. Each column is {case: value}."""
    names = list(columns)
    rows = [[columns[n][case] for n in names] for case in columns[names[0]]]
    rng = random.Random(cfg["bootstrap_seed"])
    means = lambda sample: [statistics.fmean(col) for col in zip(*sample)]
    boot = list(zip(*(means(rng.choices(rows, k=len(rows))) for _ in range(cfg["resamples"]))))
    n, cut = cfg["resamples"], int(cfg["resamples"] * .025)
    return {name: dict(delta=value, ci95=[sorted(col)[cut], sorted(col)[n - 1 - cut]])
            for name, value, col in zip(names, means(rows), boot)}


def verdict(effect, whole, cfg):
    """The registered reading of D = V5 - V4 on the primary score; `whole` is V2 - V4."""
    low, high = effect["ci95"]
    if low > 0 and effect["delta"] >= cfg["meaningful"]:
        return "breadth matters" + (", mainly" if whole > 0 and effect["delta"] / whole >= cfg["share"] else "")
    if -cfg["meaningful"] < low and high < cfg["meaningful"]:
        return "breadth matters little"
    return "general tools help" if high < 0 else "undecided"


def mentions(path):
    """In how many shell calls each tool is named. A script written earlier hides what it calls,
    and a file named after a tool counts too."""
    found = Counter()
    with path.open() as events:
        for event in map(json.loads, events):
            if event.get("type") == "tool" and event.get("name") == "shell":
                found.update(name for name, pattern in TOOLS.items() if re.search(pattern, event["arguments"]["command"]))
    return found


def analyse(refs, v4, v5, plan, seeds):
    cfg = plan["comparison"]
    fronts = refs["runs"] | dict(V4=v4, V5=v5)
    if any(set(runs) != set(refs["best"]) for runs in fronts.values()):
        raise ValueError("case sets differ from reference")
    if any(set(runs) != set(map(str, seeds)) for runs in v5.values()):
        raise ValueError("incomplete seeds")
    if any(set(runs) != set(map(str, cfg["v4_seeds"])) for runs in v4.values()):
        raise ValueError("V4 needs its registered seeds")
    primary, second = ({m: {} for m in fronts} for _ in range(2))
    for case, known in refs["best"].items():
        best = pareto(known + [p for runs in (v4, v5) for f in runs[case].values() for p in f], cfg["depth"])
        for m, runs in fronts.items():
            kept = [pareto(f, cfg["depth"]) for f in runs[case].values()]
            primary[m][case] = statistics.fmean(score(f, best, cfg["cap"]) for f in kept)
            second[m][case] = statistics.fmean(closeness(f, best) for f in kept)
    out = dict(seeds=seeds, cases=len(refs["best"]))
    for name, table in ("primary", primary), ("iwls", second):
        minus = lambda a, b: {c: table[a][c] - table[b][c] for c in table[a]}
        breadth, bare = minus("V5", "V2"), minus("V4", "V3")
        out[name] = dict(means={m: statistics.fmean(v.values()) for m, v in table.items()}, differences=compare({
            "V5-V4": minus("V5", "V4"), "V5-V2": breadth, "V2-V4": minus("V2", "V4"),
            "interaction": {c: breadth[c] - bare[c] for c in breadth}}, cfg))
    first, whole = (out["primary"]["differences"][k] for k in ("V5-V4", "V2-V4"))
    out["share"] = first["delta"] / whole["delta"] if whole["delta"] else None
    signs = {first["delta"] > 0, out["iwls"]["differences"]["V5-V4"]["delta"] < 0}
    out["scores agree"] = len(signs) == 1
    out["verdict"] = verdict(first, whole["delta"], cfg) if seeds == plan["seeds"] else "pilot: no verdict"
    return out


def collect(root, cases, seeds):
    fronts, traces = {c: {} for c in cases}, {}
    for host in read(root / "hosts.json"):
        for case in host["cases"]:
            for seed in seeds:
                folder = root / host["prefix"] / case / f"freehand-{seed}"
                fronts[case][str(seed)], trace = audit(folder, seed)
                row = read(folder / "run.json")
                traces[f"{case}-{seed}"] = trace | dict(
                    host=host["host"], calls=mentions(root / host["prefix"] / (row["task"] + ".jsonl")),
                    cpu=row["broker"]["cpu_seconds"], requests=row["spent"]["requests"], refused=row["refused"])
    return fronts, traces


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("root", type=Path)
    parser.add_argument("v4", type=Path)
    parser.add_argument("stage", choices=("pilot", "final"))
    args = parser.parse_args()
    if args.root.resolve().is_relative_to(Path(__file__).resolve().parents[1]):
        parser.error("reports must stay outside the checkout")
    plan, refs = read(Path("configs/agentq/v5.json")), read(args.root / "references.json")
    seeds = plan["comparison"]["pilot_seeds"] if args.stage == "pilot" else plan["seeds"]
    v5, traces = collect(args.root, refs["best"], seeds)
    summary = analyse(refs, read(args.v4), v5, plan, seeds)
    groups = traces.values()
    shares = [t["share"] for t in groups if t["share"] is not None and not t["missing"]]
    summary["use"] = dict(
        runs=len(groups), refused=sum(t["refused"] for t in groups), engine_users=sum(t["first"] is not None for t in groups),
        engine_share=statistics.fmean(shares) if shares else None, missing=sum(t["missing"] for t in groups),
        first=statistics.median([t["first"] for t in groups if t["first"] is not None] or [0]),
        cpu=statistics.fmean(t["cpu"] for t in groups), requests=statistics.fmean(t["requests"] for t in groups),
        runs_naming={n: sum(n in t["calls"] for t in groups) for n in TOOLS}, calls_naming=sum((t["calls"] for t in groups), Counter()))
    dump(args.root / f"{args.stage}.json", dict(summary=summary, traces=traces, fronts=v5))
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()

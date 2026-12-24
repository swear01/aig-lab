"""Measure what each ABC flow adds to a Pareto front per CPU second, and pick a portfolio.

    python3 -m harness.flow_profile run --config configs/baseline/flow-profile.json \
        --states early=RELAY_BATCH late=RELAY_BATCH --image IMAGE --cpusets SLOT --out DIR
    python3 -m harness.flow_profile report DIR [DIR ...] [--portfolio N] [--exclude CASE ...] [--stages LABEL ...]

`run` takes graphs from the fronts of finished relay batches (the label names how far that
search had stalled; `starts` means the compiled starting graphs of any batch) and applies
every flow to them. `report` scores each result the way harness.front_score does: the drop
of the 1/d-weighted log area of that front, 0 if the result is dominated. The portfolio is
the set of flows whose uniform mix comes closest to the best rate of each state, as a
geometric mean over states, so a flow is added only if it helps where the others do not.
`run` needs Docker and cgroup v2.
"""

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
from pathlib import Path
import subprocess
from statistics import fmean

from bench import resources as limits
from bench.verify import verify
from harness import containers, slots
from harness.baseline import git
from harness.common import ROOT, dump, read
from harness.front_score import pareto

BANDS = ("shallow", "middle", "deep")
FLOOR = 0.03


def gain(front, depth, ands, cap, limit):
    """Drop of the 1/d-weighted mean log area when a circuit joins a front of [depth, ands]
    points, shallowest first. This is the change of the logarithm behind harness.front_score,
    with a depth that had no circuit counted at the cap."""
    last = min(limit, max(front[-1][0], depth))
    total = weights = at = 0
    old = None
    for d in range(max(1, min(front[0][0], depth)), last + 1):
        while at < len(front) and front[at][0] <= d:
            old = front[at][1]
            at += 1
        weights += 1 / d
        if d >= depth and (old is None or ands < old):
            total += min(math.log(cap), math.log(cap if old is None else old / max(ands, 1))) / d
    return total / weights if weights else 0


def pick(front, count):
    """Evenly spaced points of a front, always with both ends, and their depth band."""
    count = min(count, len(front))
    chosen = sorted({round(i * (len(front) - 1) / max(1, count - 1)) for i in range(count)})
    return [(i, BANDS[min(2, 3 * i // len(front))]) for i in chosen]


def collect(cfg, sources, out):
    """Copy verified graphs of relay fronts into one folder per case."""
    cases = {}
    for label, batch in sources:
        record = read(batch / "batch.json")["config"]
        if len(record["profiles"]) != 1:
            raise ValueError(f"expected one search mode per batch: {batch}")
        mode, = record["profiles"]
        for name in record["cases"]:
            if name not in cfg["cases"]:
                continue
            folder = batch / name
            if label == "starts":
                runs = [(0, folder / "starts", read(folder / "starts/starts.json"))]
            else:
                runs = [(s, folder / f"{mode}-{s}", read(folder / f"{mode}-{s}/run.json")["front"])
                        for s in cfg["source_seeds"]]
            for seed, path, rows in runs:
                front = pareto([(r["depth"], r["ands"]) for r in rows], cfg["depth_limit"])
                files = {(r["depth"], r["ands"]): r["file"] for r in rows}
                for i, band in pick(front, cfg["points"]):
                    data = (path / files[tuple(front[i])]).read_bytes()
                    states = cases.setdefault(name, [])
                    file = f"{len(states)}.aig"
                    (out / name).mkdir(exist_ok=True)
                    (out / name / file).write_bytes(data)
                    states.append(dict(file=file, stage=label, seed=seed, band=band, depth=front[i][0],
                                       ands=front[i][1], front=front))
            if name not in cases:
                raise ValueError(f"no front point within the depth limit: {batch} {name}")
            (out / name / "truth").write_bytes((folder / "truth").read_bytes())
    return cases


def measure(cfg, out, image, resources, cpuset, name, states):
    folder, target = out / name, out / name / "out"
    target.mkdir()
    truth = (folder / "truth").read_bytes()
    dump(folder / "states.json", states)
    for state in states:
        found = verify((folder / state["file"]).read_bytes(), truth)
        if not found["equivalent"] or any(found[k] != state[k] for k in ("ands", "depth")):
            raise ValueError(f"invalid source graph: {name} {state['file']}")
    command = ["docker", "run", "--rm", "--network=none", "--read-only", "--user", f"{os.getuid()}:{os.getgid()}",
               *limits.docker_args(resources, cpuset)]
    for directory in ("harness", "bench"):
        command += ["-v", f"{ROOT}/{directory}:/repo/{directory}:ro"]
    command += ["-v", f"{folder}:/states:ro", "-v", f"{target}:/out", "-v", f"{out}/config.json:/config.json:ro",
                "-w", "/repo", "--entrypoint", "python3", image, "-B", "-m", "harness.flow_profile_guest"]
    with slots.reserve(resources, cpuset):
        report = json.loads(subprocess.check_output(command))
    slots.validate_cgroup(report["cgroup"], resources, cpuset)
    if report["cgroup"]["memory.events"]["oom"]:
        raise RuntimeError(f"container memory exhaustion: {folder}")
    checked = {}
    for path in target.glob("*.aig"):
        checked[path.stem] = verify(path.read_bytes(), truth)
    for row in report["rows"]:
        state = states[row["state"]]
        row["gain"] = 0
        if row["status"] != "done" or any(d <= row["depth"] and a <= row["ands"] for d, a in state["front"]):
            continue
        found = checked[row["graph"]]
        if not found["equivalent"]:
            row["status"] = "wrong"
        elif any(found[k] != row[k] for k in ("ands", "depth")):
            raise ValueError(f"size mismatch: {name} {row}")
        else:
            row["gain"] = gain(state["front"], row["depth"], row["ands"], cfg["cap"], cfg["depth_limit"])
    dump(folder / "rows.json", report)
    print(name, len(report["rows"]), round(report["cpu"]), flush=True)


def load(folders, exclude=(), stages=None):
    """{flow: {(folder, case, state): [rows]}} and the description of each state."""
    table, states = defaultdict(lambda: defaultdict(list)), {}
    for folder in folders:
        cfg = read(folder / "config.json")
        for case in cfg["cases"]:
            if case in exclude:
                continue
            for i, state in enumerate(read(folder / case / "states.json")):
                if not stages or state["stage"] in stages:
                    states[str(folder), case, i] = state
            for row in read(folder / case / "rows.json")["rows"]:
                if (str(folder), case, row["state"]) not in states:
                    continue
                table[cfg["flows"][row["flow"]]][str(folder), case, row["state"]].append(row)
    return table, states


def rates(table):
    """Mean gain and mean CPU seconds of every flow on every state."""
    return {flow: {s: (fmean(r["gain"] for r in runs[s]), fmean(r["cpu"] for r in runs[s]))
                   for s in runs} for flow, runs in table.items()}


def value(flows, mean, top):
    """Mean log share of the best known gain rate that a uniform mix of the flows reaches.

    top is {state: best rate of any flow}. The floor keeps a state that the mix cannot
    improve from outweighing all others."""
    total = 0
    for s, best in top.items():
        cells = [mean[f][s] for f in flows if s in mean[f]]
        total += math.log(FLOOR + sum(g for g, _ in cells) / max(1e-9, sum(c for _, c in cells)) / best)
    return total / len(top)


def portfolio(mean, count):
    """Greedy additions, each followed by removals that do not cost anything."""
    top = {}
    for cells in mean.values():
        for s, (g, c) in cells.items():
            if g:
                top[s] = max(top.get(s, 0), g / c)
    chosen, trace = [], []
    while top and len(chosen) < min(count, len(mean)):
        best = max((f for f in mean if f not in chosen), key=lambda f: value([*chosen, f], mean, top))
        if chosen and value([*chosen, best], mean, top) <= value(chosen, mean, top):
            break
        chosen.append(best)
        for old in chosen[:-1]:
            rest = [f for f in chosen if f != old]
            if value(rest, mean, top) >= value(chosen, mean, top):
                chosen = rest
        trace.append((value(chosen, mean, top), list(chosen)))
    return trace


def report(folders, count, exclude, stages):
    table, states = load(folders, exclude, stages)
    mean = rates(table)
    groups = sorted({(s["stage"], s["band"]) for s in states.values()}, key=lambda g: (g[0], BANDS.index(g[1])))
    print("gain per CPU second, x 1e-6; columns are", ", ".join("/".join(g) for g in groups))
    rows = []
    for flow, cells in mean.items():
        by = []
        for group in groups:
            here = [cells[s] for s in cells if (states[s]["stage"], states[s]["band"]) == group]
            by.append(1e6 * sum(g for g, _ in here) / max(1e-9, sum(c for _, c in here)))
        runs = [r for rows_ in table[flow].values() for r in rows_]
        done = [r for r in runs if r["status"] == "done"]
        hits = sum(r["gain"] > 0 for r in runs) / len(runs)
        # Share of different graphs: 1 / repeats means that the flow ignores its seed.
        fresh = fmean(len({r["graph"] for r in rows_ if "graph" in r}) / len(rows_) for rows_ in table[flow].values())
        rows.append((sum(by), f'{" ".join(f"{x:7.0f}" for x in by)} | cpu {fmean(r["cpu"] for r in runs):6.2f} '
                     f'hit {hits:5.3f} fresh {fresh:4.2f} lost {len(runs) - len(done):4d} | {flow}'))
    for _, line in sorted(rows, reverse=True):
        print(line)
    if count:
        chosen = []
        for score, chosen in portfolio(mean, count):
            print(f"\nportfolio of {len(chosen)}: {score:.4f}")
        print(json.dumps(chosen, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    actions = parser.add_subparsers(dest="action", required=True)
    go = actions.add_parser("run")
    go.add_argument("--config", type=Path, required=True)
    go.add_argument("--states", nargs="+", required=True, metavar="LABEL=DIR")
    go.add_argument("--image", required=True)
    go.add_argument("--cpusets", nargs="+", required=True)
    go.add_argument("--out", type=Path, required=True)
    show = actions.add_parser("report")
    show.add_argument("folders", nargs="+", type=Path)
    show.add_argument("--portfolio", type=int, default=0)
    show.add_argument("--exclude", nargs="*", default=[])
    show.add_argument("--stages", nargs="*")
    args = parser.parse_args()
    if args.action == "report":
        return report(args.folders, args.portfolio, args.exclude, args.stages)
    out = args.out.resolve()
    if out.is_relative_to(ROOT):
        parser.error("output must be outside repository")
    cfg = read(args.config)
    score = read(ROOT / cfg["score"])
    cfg.update(cap=score["cap"], depth_limit=score["depth_limit"])
    if len(set(cfg["flows"])) != len(cfg["flows"]) or any(
            type(cfg[k]) is not int or cfg[k] <= 0 for k in ("jobs", "repeats", "points", "flow_seconds", "seed_bits")):
        parser.error("expected distinct flows and positive integer settings")
    pairs = [item.partition("=")[::2] for item in args.states]
    if not all(label and path for label, path in pairs):
        parser.error("expected LABEL=DIR states")
    sources = [(label, Path(path)) for label, path in pairs]
    resources, _ = limits.load(ROOT / cfg["cpu"])
    slots.validate_slots(resources, args.cpusets)
    image = containers.image_id(["docker"], args.image)
    out.mkdir(mode=0o700, parents=True)
    cases = collect(cfg, sources, out)
    cfg["cases"] = list(cases)
    dump(out / "config.json", cfg)
    dump(out / "batch.json", dict(config=cfg, image=image, resources=resources, cpusets=args.cpusets,
                                  commit=git("rev-parse", "HEAD"), dirty=bool(git("status", "--porcelain")),
                                  sources=args.states))

    def worker(i):
        for name in list(cases)[i::len(args.cpusets)]:
            measure(cfg, out, image, resources, args.cpusets[i], name, cases[name])

    with ThreadPoolExecutor(len(args.cpusets)) as pool:
        list(pool.map(worker, range(len(args.cpusets))))


if __name__ == "__main__":
    main()

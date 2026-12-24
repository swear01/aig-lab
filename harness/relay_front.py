"""One paired area-saving score per seed, using each source's feasible depth caps."""

import argparse
import csv
from statistics import median
from pathlib import Path
import sys

from harness.common import read


def envelope(front, limit):
    return [min((p["ands"] for p in front if p["depth"] <= d), default=None)
            for d in range(limit + 1)]


def scores(folder, case, profile, seeds, limit):
    source = envelope(read(folder / "starts/starts.json"), limit)
    comparable = [d for d, area in enumerate(source) if area is not None]
    gain, shallow, areas = [], [], []
    for seed in seeds:
        run = read(folder / f"{profile}-{seed}/run.json")
        if (run["seed"] != seed or run["mode"] != profile or not run["front"]
                or not all(g["equivalent"] for g in run["front"])):
            raise ValueError(f"invalid run: {folder} {profile} {seed}")
        curve = envelope(run["front"], limit)
        if any(curve[d] is None or curve[d] > source[d] for d in comparable):
            raise ValueError("lost a source point")
        if comparable:
            gain.append(sum(source[d] - curve[d] for d in comparable) / len(comparable))
        shallow.append(min(g["depth"] for g in run["front"]))
        if curve[-1] is not None:
            areas.append(curve[-1])

    def summary(values):
        return [round(x, 3) for x in (median(values), min(values), max(values))] if len(values) == len(seeds) else None

    return dict(case=case, mode=profile, caps=len(comparable), gain=summary(gain), shallow=summary(shallow),
                source=source[-1], qualified=len(areas), area=summary(areas))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("--limit", type=int, required=True)
    args = parser.parse_args()
    cfg = read(args.out / "batch.json")["config"]
    rows = [scores(args.out / name, name, mode, cfg["seeds"], args.limit)
            for name in cfg["cases"] for mode in cfg["profiles"]]
    writer = csv.DictWriter(sys.stdout, fieldnames=list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)


if __name__ == "__main__":
    main()

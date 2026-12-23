"""Summarize complete relay batches at requested depths; never drop infeasible seeds."""

import argparse
from collections import Counter
import csv
from pathlib import Path
from statistics import median
import sys

from harness.common import read


def summarize(out, depths):
    cfg = read(out / "batch.json")["config"]
    for case in cfg["cases"]:
        for mode in cfg["profiles"]:
            runs = []
            counts = Counter()
            for seed in cfg["seeds"]:
                record = read(out / case / f"{mode}-{seed}" / "run.json")
                if (record["seed"] != seed or record["mode"] != mode or not record["front"]
                        or not all(g["equivalent"] for g in record["front"])):
                    raise ValueError(f"unverified or mismatched run {case} {seed} {mode}")
                for worker in record["counts"]:
                    counts.update(worker)
                runs.append(record)
            for depth in depths:
                areas = [min((g["ands"] for g in run["front"] if g["depth"] <= depth), default=None)
                         for run in runs]
                feasible = [a for a in areas if a is not None]
                yield dict(case=case, mode=mode, depth=depth, seeds=cfg["seeds"], areas=areas,
                           feasible=len(feasible), minimum=min(feasible, default=None),
                           median=median(feasible) if len(feasible) == len(areas) else None,
                           maximum=max(feasible) if len(feasible) == len(areas) else None,
                           cpu=sum(r["cpu"] for r in runs), wall=sum(r["wall"] for r in runs),
                           gpu=sum(r["gpu"] for r in runs), elapsed=sum(r["elapsed"] for r in runs),
                           pairs=counts["pairs"], gpu_pairs=counts["gpu_pairs"],
                           shrink=counts["shrink"], neutral=counts["neutral"], grow=counts["grow"],
                           deletions=counts["delete"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("--depths", nargs="+", type=int, required=True)
    args = parser.parse_args()
    rows = list(summarize(args.out, args.depths))
    writer = csv.DictWriter(sys.stdout, fieldnames=list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)


if __name__ == "__main__":
    main()

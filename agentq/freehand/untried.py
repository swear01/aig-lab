"""Record the runs that are not tried because the provider refused the first ones of the same case at the first request.

    python3 -m agentq.freehand.untried --batch BATCH --after 2

Follows docs/protocol.md, "擴充題". A run counts if no request of it was ever answered. The runner then skips the recorded
runs, and a batch that solves the refused cases sees them as refused. No runner may be working in BATCH meanwhile.
"""

import argparse
from pathlib import Path
import time

from harness.common import dump, read

from .run import MODE


def cases(batch, after):
    """The cases whose first runs, in the order of the configuration, were all refused at once."""
    cfg = read(batch / "batch.json")["config"]
    found = []
    for name in cfg["cases"]:
        paths = [batch / name / f"{MODE}-{seed}/run.json" for seed in cfg["seeds"][:after]]
        runs = [read(path) for path in paths if path.exists()]
        if len(runs) == after and all(run["refused"] and run["spent"]["requests"] == run["refusals"] for run in runs):
            found.append(name)
    return found, cfg


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--batch", required=True, type=Path)
    parser.add_argument("--after", required=True, type=int, help="how many refused runs settle a case")
    args = parser.parse_args()
    if not 0 < args.after < len(read(args.batch / "batch.json")["config"]["seeds"]):
        parser.error("--after must leave runs to skip")
    found, cfg = cases(args.batch, args.after)
    for name in found:
        for seed in cfg["seeds"][args.after:]:
            folder = args.batch / name / f"{MODE}-{seed}"
            if (folder / "run.json").exists():
                continue
            if any(folder.glob("attempt-*")):  # Running or interrupted: it was tried.
                print(f"left as it is: {folder}")
                continue
            folder.mkdir(parents=True, exist_ok=True)
            dump(folder / "run.json", dict(
                task=None, name=name, seed=seed, mode=MODE, outcome="not tried", refused=True, refusals=0, front=[], audit=[],
                reason=f"the first {args.after} runs of this case were refused at the first request",
                time=time.strftime("%Y-%m-%dT%H:%M:%S%z"), stopped=None, cut=False, compute_spent=None,
                spent=dict(cpu_seconds=0, solve_seconds=0, output_tokens=0, requests=0), broker=dict(queue_seconds=0), client={}))
            print(name, seed)


if __name__ == "__main__":
    main()

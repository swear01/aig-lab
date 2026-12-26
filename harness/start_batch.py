"""Translate many cases and store only the starting circuits, as a batch that harness.front_score reads.

    python3 -m harness.start_batch --config configs/baseline/starts.json --jobs N --out DIR [--data DIR] [--cases NAME ...]

No search runs. The config names the cases and the file of circuit templates, see harness/function_aig.py.
DIR/CASE/starts holds the graphs. DIR/CASE/starts-0/run.json holds their front and the CPU seconds of the
translation. The same version always gives the same circuits, so there is one run per case and
front_score's interval has no width. If a case fails, the batch is not complete; run it again in a new folder.
"""

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
import platform
import re

from harness.baseline import git
from harness.common import ROOT, dump, read
from harness.front_score import pareto
from harness.relay_batch import compiled


def translate(name, out, templates, data):
    folder = out / name
    _, seconds = compiled(name, folder, templates, data)
    records = read(folder / "starts/starts.json")  # compile_case has checked every graph with bench.verify
    front = pareto([(r["depth"], r["ands"]) for r in records], float("inf"))
    (folder / "starts-0").mkdir()
    dump(folder / "starts-0/run.json", dict(
        mode="starts", seed=0, compile_cpu_seconds=round(seconds, 2), graphs=len(records),
        front=[dict(depth=depth, ands=ands, equivalent=True) for depth, ands in front]))
    return f"{name}: {seconds:.1f} CPU s, {len(records)} graphs, depth:ands " + " ".join(f"{d}:{a}" for d, a in front)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--jobs", type=int, required=True, help="cases translated at the same time")
    parser.add_argument("--data", type=Path, help="folder with further cases that are not in the repository")
    parser.add_argument("--cases", nargs="+", help="replaces the list of the config")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    out = args.out.resolve()
    if out.is_relative_to(ROOT):
        parser.error("output must be outside repository")
    cfg = read(args.config)
    cases = args.cases or cfg["cases"]
    if not cases or len(set(cases)) != len(cases) or not all(re.fullmatch(r"[a-zA-Z0-9_-]+", name) for name in cases):
        parser.error("expected distinct case names")
    if args.jobs < 1 or args.data and not args.data.is_dir():
        parser.error("expected at least one job, and --data must be a folder")
    templates = read(ROOT / cfg["templates"])
    out.mkdir(mode=0o700, parents=True)
    dump(out / "batch.json", dict(
        config=dict(cases=cases, seeds=[0], profiles=["starts"], templates=templates),
        commit=git("rev-parse", "HEAD"), dirty=bool(git("status", "--porcelain")), host=platform.node(),
        python=platform.python_version(), jobs=args.jobs, data=str(args.data.resolve()) if args.data else None))
    failed = []
    with ProcessPoolExecutor(args.jobs) as pool:
        jobs = {pool.submit(translate, name, out, templates, args.data): name for name in cases}
        for job in as_completed(jobs):
            try:
                print(job.result(), flush=True)
            except Exception as error:
                failed.append(jobs[job])
                print(f"{jobs[job]}: FAILED {error!r}", flush=True)
    if failed:
        raise SystemExit(f"failed: {' '.join(sorted(failed))}")


if __name__ == "__main__":
    main()

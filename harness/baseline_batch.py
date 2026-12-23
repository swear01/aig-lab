"""Run harness.baseline for every start, seed and case of a batch, one job per CPU set. Calls no model.

    python3 -m harness.baseline_batch --batch configs/baseline/calibration.json \
        --image sha256:... --cpusets 20-23 24-27 28-31 --out /var/tmp/aig-lab/NAME

Jobs start in the listed order of cases, first seed first. The truth table comes from the
case's function.py. A failed job is reported and does not stop the others.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import platform
import queue
import subprocess
import sys
import threading

from bench import resources, run
from harness import slots
from harness.baseline import cpu_model, git, settings
from harness.common import ROOT, dump

FIELDS = {"purpose": str, "config": str, "data": str, "cases": list, "starts": list, "seeds": list}


def load(path):
    batch = json.loads(Path(path).read_bytes())
    if (not isinstance(batch, dict) or batch.keys() != FIELDS.keys()
            or any(type(batch[k]) is not t or not batch[k] for k, t in FIELDS.items())):
        raise ValueError(f"baseline batch requires nonempty {sorted(FIELDS)}")
    if (any(type(c) is not str for c in batch["cases"]) or any(s not in ("function", "rtl", "truth") for s in batch["starts"])
            or any(type(s) is not int for s in batch["seeds"])):
        raise ValueError("cases must be names, starts function, rtl or truth, seeds integers")
    for key in ("cases", "starts", "seeds"):
        if len(set(batch[key])) != len(batch[key]):
            raise ValueError(f"repeated {key}")
    settings(ROOT / batch["config"])
    return batch


def table(folder):
    """Truth rows of a public case, one per output, highest input first."""
    case = json.loads((folder / "case.json").read_bytes())
    n, m = run.dimensions(case)
    if "fields" in case:
        raise ValueError("cases with fields are not supported")
    env = {}
    exec(compile((folder / "function.py").read_bytes(), "function.py", "exec"), env)
    if not callable(env.get("f")):
        raise ValueError(f"{folder.name}: function.py must define a callable f")
    values = [env["f"](x) for x in reversed(range(1 << n))]
    if any(type(v) is not int or not 0 <= v < 1 << m for v in values):
        raise ValueError(f"{folder.name}: f must return integers in range")
    return b"".join(bytes(48 + (v >> bit & 1) for v in values) + b"\n" for bit in range(m))


def summary(out, name):
    try:
        report = json.loads((out / name / "baseline.json").read_bytes())
    except (OSError, ValueError):
        return dict(job=name, status="no_report")
    return dict(job=name, status=report["status"], error=report.get("error"), starts=report.get("starts"),
                memory_peak_mib=report.get("memory_peak_mib"), wall_seconds=report["wall_seconds"],
                checkpoints=[{k: row.get(k) for k in ("budget", "ands", "depth", "qualified")}
                             | dict(front=[[g["ands"], g["depth"]] for g in row["front"]]) for row in report.get("checkpoints", [])])


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--batch", type=Path, required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--cpusets", nargs="+", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    batch = load(args.batch)
    config = ROOT / batch["config"]
    profile, _ = resources.load(ROOT / settings(config)["resources"])
    slots.validate_slots(profile, args.cpusets)
    out = args.out.resolve()
    if out.is_relative_to(ROOT):
        parser.error("--out must be outside the repository")
    out.mkdir(mode=0o700, parents=True)
    dump(out / "batch.json", dict(batch=batch, commit=git("rev-parse", "HEAD"),
                                  dirty=bool(git("status", "--porcelain")), host=platform.node(),
                                  cpu_model=cpu_model(), image=args.image, cpusets=args.cpusets,
                                  config=settings(config), resources=profile))
    (out / "truth").mkdir()
    for case in batch["cases"]:
        (out / "truth" / case).write_bytes(table(ROOT / batch["data"] / case))

    printing = threading.Lock()
    free = queue.SimpleQueue()
    for cpuset in args.cpusets:
        free.put(cpuset)

    def job(case, start, seed):
        name = f"{case}-{start}-{seed}"
        cpuset = free.get()
        try:
            with (out / f"{name}.log").open("wb") as log:
                subprocess.run([sys.executable, "-B", "-m", "harness.baseline", "--config", config,
                                "--case", ROOT / batch["data"] / case, "--truth", out / "truth" / case,
                                "--start", start, "--seed", str(seed), "--image", args.image,
                                "--cpuset", cpuset, "--out", out / name], cwd=ROOT, stdout=log, stderr=log)
            row = summary(out, name)
        except Exception as error:
            row = dict(job=name, status="no_report", error=repr(error))
        finally:
            free.put(cpuset)
        with printing:
            print(json.dumps(row), flush=True)
        return row

    with ThreadPoolExecutor(len(args.cpusets)) as pool:
        rows = list(pool.map(lambda key: job(*key), [
            (case, start, seed) for seed in batch["seeds"] for start in batch["starts"] for case in batch["cases"]]))
    dump(out / "summary.json", rows)
    return any(row["status"] != "complete" for row in rows)


if __name__ == "__main__":
    raise SystemExit(main())

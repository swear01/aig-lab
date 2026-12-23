"""Non-LLM baseline: search one case with Yosys and ABC under a CPU budget. Calls no model.

    python3 -m harness.baseline --config configs/baseline/cpu.json --case DIR --truth FILE \
        --start rtl|truth --seed N --image sha256:... --cpuset 0-3 --out NEW_DIR

DIR holds the public task.txt, function.py and case.json. An rtl start also needs ref.v with
a module named top. A truth start builds multiplexer graphs from the full table and sees no
structure. One run saves the best graph at every CPU checkpoint, so short and long budgets
come from the same search. The host verifier checks every saved graph.
"""

import argparse
import base64
import json
from pathlib import Path
import platform
import subprocess
import time
import zlib

from bench import resources, run
from bench.verify import MAX_ANDS, verify
from harness import slots
from harness.common import ROOT, dump

FIELDS = {"purpose": str, "resources": str, "jobs": int, "checkpoints_cpu_seconds": list, "wall_seconds": int,
          "job_cpu_seconds": int, "slack": float, "restart_probability": float, "synthesis": str, "flows": list}
# Container start, setup and the last snapshot happen outside the search's own wall limit.
MARGIN_SECONDS = 600
# All graphs share one 8 MiB stdout, and each has at most MAX_ANDS gates.
MAX_CHECKPOINTS = 10


def settings(path):
    cfg = json.loads(Path(path).read_bytes())
    if not isinstance(cfg, dict) or cfg.keys() != FIELDS.keys() or any(
            type(cfg[k]) is not t and not (t is float and type(cfg[k]) is int) for k, t in FIELDS.items()):
        raise ValueError(f"baseline configuration requires exactly {sorted(FIELDS)}")
    points = cfg["checkpoints_cpu_seconds"]
    if (not 1 <= len(points) <= MAX_CHECKPOINTS or any(type(p) is not int or p <= 0 for p in points)
            or points != sorted(set(points))):
        raise ValueError(f"checkpoints must be 1 to {MAX_CHECKPOINTS} increasing positive integers")
    if any(cfg[k] <= 0 for k in ("jobs", "wall_seconds", "job_cpu_seconds")):
        raise ValueError("jobs and time limits must be positive")
    if not 0 <= cfg["slack"] < 1 or not 0 <= cfg["restart_probability"] <= 1:
        raise ValueError("invalid slack or restart probability")
    if not cfg["flows"] or any(type(f) is not str or not f.strip() for f in cfg["flows"]):
        raise ValueError("flows must be nonempty ABC command strings")
    return cfg


def git(*args):
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, check=True).stdout.strip()


def cpu_model():
    return next(line.split(":", 1)[1].strip() for line in Path("/proc/cpuinfo").read_text().splitlines()
                if line.startswith("model name"))


def solver(cfg, verilog, seed):
    head = f"CONFIG = {cfg!r}\nVERILOG = {verilog!r}\nSEED = {seed!r}\nMAX_ANDS = {MAX_ANDS}\n"
    return head + (ROOT / "harness/baseline_guest.py").read_text()


def check(record, truth, case):
    """Replace the reported size of each saved graph with the host verifier's result."""
    points = []
    for point in record["checkpoints"]:
        row = {k: v for k, v in point.items() if k not in ("graph", "ands", "depth")}
        if point["graph"] is None:
            # A graph start can exceed the verifier's format. It is a poor result, not a fault.
            points.append((dict(row, ands=point["ands"], depth=point["depth"], qualified=False,
                                unverified="over the verifier's AND limit"), None))
            continue
        graph = zlib.decompress(base64.b64decode(point["graph"]))
        try:
            verdict = verify(graph, truth, dimensions=(case["inputs"], case["outputs"]))
        except ValueError as error:
            verdict = dict(error=str(error))
        else:
            if verdict["equivalent"] and (verdict["ands"], verdict["depth"]) != (point["ands"], point["depth"]):
                verdict = dict(error="reported size differs from the verified graph", verified=verdict)
        verdict["qualified"] = bool(verdict.get("equivalent") and verdict["depth"] <= case["depth"])
        points.append((dict(row, **verdict), graph))
    return points


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--case", type=Path, required=True)
    parser.add_argument("--truth", type=Path, required=True)
    parser.add_argument("--start", choices=("rtl", "truth"), required=True)
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--cpuset", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()

    cfg = settings(args.config)
    profile, _ = resources.load(ROOT / cfg["resources"])
    out = args.out.resolve()
    if out.is_relative_to(ROOT):
        parser.error("--out must be outside the repository")
    out.mkdir(mode=0o700, parents=True)
    (out / "task").mkdir()
    (out / "graphs").mkdir()
    files = {name: run.read_file(args.case / name, run.MAX_SOURCE) for name in run.PUBLIC_FILES}
    for name, data in files.items():
        (out / "task" / name).write_bytes(data)
    case = json.loads(files["case.json"])
    run.dimensions(case)
    truth = run.read_file(args.truth, run.MAX_TRUTH)
    verilog = run.read_file(args.case / "ref.v", run.MAX_SOURCE).decode() if args.start == "rtl" else None
    source = solver(cfg, verilog, args.seed)
    (out / "solver.py").write_text(source)

    report = dict(versions={}, commit=git("rev-parse", "HEAD"), dirty=bool(git("status", "--porcelain")),
                  host=platform.node(), cpu_model=cpu_model(), config=cfg, start=args.start, seed=args.seed, case=case,
                  sha256=dict(truth=run.digest(truth), solver=run.digest(source.encode()),
                              verifier=run.digest((ROOT / "bench/verify.py").read_bytes()),
                              **{name: run.digest(data) for name, data in files.items()}))
    began = time.monotonic()
    try:
        run.preflight(out, case, report, truth)
        docker, limits = run.local_docker(out, report, args.image, ROOT / cfg["resources"], args.cpuset)
        began = time.monotonic()
        with slots.reserve(profile, args.cpuset):
            code = run.run_solver(docker, limits, out, report["versions"]["image_id"], began + cfg["wall_seconds"] + MARGIN_SECONDS)
        if code:
            raise RuntimeError(f"search exited {code}: " + (out / "solver.stderr").read_text(errors="replace")[-2000:])
        record = json.loads((out / "solver.stdout").read_bytes())
        points = check(record, truth, case)
        for row, graph in points:
            if graph is not None:
                (out / "graphs" / f"{row['budget']}.aig").write_bytes(graph)
        report.update(status="complete", setup_cpu_seconds=record["setup_cpu_seconds"], starts=record["starts"],
                      memory_peak_mib=record["memory_peak_mib"], flows=record["flows"], checkpoints=[row for row, _ in points])
        if any("error" in row or row.get("equivalent") is False for row, _ in points):
            report["status"] = "verification_failed"
    except Exception as error:
        report.update(status="infrastructure_error", error=str(error))
    report["wall_seconds"] = round(time.monotonic() - began, 2)
    dump(out / "baseline.json", report)
    print(json.dumps({k: report.get(k) for k in ("status", "error", "checkpoints")}, indent=2))
    return report["status"] != "complete"


if __name__ == "__main__":
    raise SystemExit(main())

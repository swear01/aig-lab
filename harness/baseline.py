"""Non-LLM baseline: search one case with Yosys and ABC under a CPU budget. Calls no model.

    python3 -m harness.baseline --config configs/baseline/cpu.json --case DIR --truth FILE \
        --start function|rtl|truth --seed N --image sha256:... --cpuset 0-3 --out NEW_DIR

DIR holds the public task.txt, function.py and case.json. A function start compiles function.py
with every circuit template of the configuration (harness.function_aig). An rtl start needs
ref.v with a module named top. A truth start builds multiplexer graphs from the full table and
sees no structure. One run saves the Pareto front of ANDs and depth at every CPU checkpoint, so
short and long budgets come from the same search. The host verifier checks every saved graph.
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
from harness import function_aig, slots
from harness.common import ROOT, dump

FIELDS = {"purpose": str, "resources": str, "jobs": int, "checkpoints_cpu_seconds": list, "wall_seconds": int,
          "job_cpu_seconds": int, "slack": float, "restart_probability": float, "synthesis": str,
          "templates": str, "flows": list}
# Container start, setup and the last snapshot happen outside the search's own wall limit.
MARGIN_SECONDS = 600
# The checkpoints share one stdout, so more of them leave less room for the graphs of each.
MAX_CHECKPOINTS = 10
# The rest of the stdout limit is for the statistics.
MAX_OUTPUT = run.MAX_AIGER * 7 // 8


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
    function_aig.styles(json.loads((ROOT / cfg["templates"]).read_bytes()))
    return cfg


def git(*args, root=ROOT):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=True).stdout.strip()


def cpu_model():
    return next(line.split(":", 1)[1].strip() for line in Path("/proc/cpuinfo").read_text().splitlines()
                if line.startswith("model name"))


def solver(cfg, verilog, graphs, seed):
    head = f"CONFIG = {cfg!r}\nVERILOG = {verilog!r}\nGRAPHS = {graphs!r}\nSEED = {seed!r}\nMAX_ANDS = {MAX_ANDS}\n"
    head += f"MAX_OUTPUT = {MAX_OUTPUT}\n"
    return head + (ROOT / "harness/baseline_guest.py").read_text()


def check(record, truth, case):
    """Verify every saved graph. Return the checkpoints and the graphs by SHA-256."""
    graphs = {name: zlib.decompress(base64.b64decode(text)) for name, text in record["graphs"].items()}
    verdicts = {}
    for name, graph in graphs.items():
        if run.digest(graph) != name:
            verdicts[name] = dict(error="graph differs from its SHA-256")
            continue
        try:
            verdicts[name] = verify(graph, truth, dimensions=(case["inputs"], case["outputs"]))
        except ValueError as error:
            verdicts[name] = dict(error=str(error))
    points = []
    for point in record["checkpoints"]:
        rows = []
        for saved in point["front"]:
            row = {k: v for k, v in saved.items() if k != "graph"}
            if saved["graph"] is not None:  # otherwise the row says why it is unverified
                verdict = verdicts[saved["graph"]]
                if verdict.get("equivalent") and (verdict["ands"], verdict["depth"]) != (row["ands"], row["depth"]):
                    verdict = dict(verdict, error="reported size differs from the verified graph")
                row.update(verdict, file=f"{saved['graph']}.aig")
            row["qualified"] = bool(row.get("equivalent") and "error" not in row and row["depth"] <= case["depth"])
            rows.append(row)
        # The headline is the smallest qualified graph, or else the one closest to the depth limit.
        best = min(rows, key=lambda r: (not r["qualified"], max(0, r["depth"] - case["depth"]), r["ands"]))
        points.append(dict(point, **{k: best[k] for k in ("ands", "depth", "qualified")}, front=rows))
    return points, graphs


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--case", type=Path, required=True)
    parser.add_argument("--truth", type=Path, required=True)
    parser.add_argument("--start", choices=("function", "rtl", "truth"), required=True)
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
    graphs, compile_seconds = None, None
    if args.start == "function":
        began = time.monotonic()
        templates = json.loads((ROOT / cfg["templates"]).read_bytes())
        records = function_aig.compile_case(args.case, truth, templates, out / "starts")
        graphs = [base64.b64encode(zlib.compress((out / "starts" / r["file"]).read_bytes(), 9)).decode() for r in records]
        compile_seconds = round(time.monotonic() - began, 2)
    source = solver(cfg, verilog, graphs, args.seed)
    (out / "solver.py").write_text(source)

    report = dict(versions={}, commit=git("rev-parse", "HEAD"), dirty=bool(git("status", "--porcelain")),
                  host=platform.node(), cpu_model=cpu_model(), config=cfg, start=args.start,
                  compile_seconds=compile_seconds, seed=args.seed, case=case,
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
        points, saved = check(record, truth, case)
        for name, graph in saved.items():
            (out / "graphs" / f"{name}.aig").write_bytes(graph)
        report.update(status="complete", setup_cpu_seconds=record["setup_cpu_seconds"], starts=record["starts"],
                      memory_peak_mib=record["memory_peak_mib"], flows=record["flows"], checkpoints=points)
        if any("error" in row or row.get("equivalent") is False for point in points for row in point["front"]):
            report["status"] = "verification_failed"
    except Exception as error:
        report.update(status="infrastructure_error", error=str(error))
    report["wall_seconds"] = round(time.monotonic() - began, 2)
    dump(out / "baseline.json", report)
    print(json.dumps({k: report.get(k) for k in ("status", "error", "checkpoints")}, indent=2))
    return report["status"] != "complete"


if __name__ == "__main__":
    raise SystemExit(main())

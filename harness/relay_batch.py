"""Run the model-free relay development matrix. Trusted local configs only."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import platform
import subprocess
import time

from bench import resources as limits
from bench.verify import verify
from harness.baseline import git
from harness.baseline_batch import table
from harness.common import ROOT, dump
from harness.function_aig import compile_case
from harness import slots


def prepare(cfg, out):
    templates = json.loads(Path(json.loads(Path(cfg["short"]).read_bytes())["templates"]).read_bytes())
    for name in cfg["cases"]:
        folder = out / name
        folder.mkdir()
        case = ROOT / "data/baseline" / name
        if name in cfg["extra"]:
            case = folder
            spec = cfg["extra"][name].copy()
            expression = spec.pop("expression")
            (case / "function.py").write_text(f"def f(x: int) -> int:\n    return {expression}\n")
            dump(case / "case.json", spec)
        truth = table(case)
        (folder / "truth").write_bytes(truth)
        compile_case(case, truth, templates, folder / "starts")
        yield name, json.loads((case / "case.json").read_bytes())


def job(cfg, out, image, resources, cpuset, item):
    name, case, seed, mode = item
    folder = out / name
    target = folder / f"{mode}-{seed}"
    target.mkdir()
    cmd = ["docker", "run", "--rm", "--network=none", "--read-only",
           "--user", f"{os.getuid()}:{os.getgid()}", *limits.docker_args(resources, cpuset)]
    cmd.extend(["-v", f"{ROOT}:/repo:ro", "-v", f"{folder}/starts:/starts:ro",
                "-v", f"{target}:/out", "-v", f"{out}/config.json:/config.json:ro",
                "-w", "/repo", "--entrypoint", "python3", image, "-B", "-m", "harness.relay_guest",
                "/config.json", mode, str(seed), str(case["depth"])])
    start = time.monotonic()
    with slots.reserve(resources, cpuset):
        data = subprocess.check_output(cmd)
    report = json.loads(data)
    report.update(seed=seed, mode=mode, cpuset=cpuset, elapsed=time.monotonic()-start, gpu=0)
    truth = (folder / "truth").read_bytes()
    for row in report["front"]:
        result = verify((target / row["file"]).read_bytes(), truth, dimensions=(case["inputs"], case["outputs"]))
        if not result["equivalent"] or any(result[k] != row[k] for k in ("ands", "depth")):
            raise ValueError((target, row, result))
        row.update(result)
    dump(target / "run.json", report)
    print(name, seed, mode, min((r["ands"] for r in report["front"] if r["depth"] <= case["depth"]), default=None),
          flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--cpusets", nargs="+", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    out = args.out.resolve()
    if out.is_relative_to(ROOT):
        parser.error("output must be outside repository")
    cfg = json.loads(args.config.read_bytes())
    resources, _ = limits.load(cfg["cpu"])
    if resources["gpus"]:
        parser.error("CPU profile required")
    if not 0 < cfg["abc_workers"] < cfg["jobs"] or cfg["jobs"] != resources["cpus"]:
        parser.error("reserve workers for ABC and exact search within the CPU profile")
    if any(cfg[k] <= 0 for k in ("wall_seconds", "flow_seconds", "targets", "divisors", "walk_steps")):
        parser.error("positive budgets and window sizes required")
    if set(cfg["profiles"]) - {"short", "mixed", "delete", "greedy", "neutral", "walk"}:
        parser.error("unknown profile")
    slots.validate_slots(resources, args.cpusets)
    image = subprocess.check_output(["docker", "image", "inspect", "--format", "{{.Id}}", args.image], text=True).strip()
    out.mkdir(mode=0o700)
    dump(out / "config.json", cfg)
    dump(out / "batch.json", dict(config=cfg, image=image, resources=resources, cpusets=args.cpusets,
                                  commit=git("rev-parse", "HEAD"), host=platform.node()))
    cases = list(prepare(cfg, out))
    jobs = [(name, case, seed, mode) for seed in cfg["seeds"] for name, case in cases for mode in cfg["profiles"]]

    def worker(i):
        for item in jobs[i::len(args.cpusets)]:
            job(cfg, out, image, resources, args.cpusets[i], item)

    with ThreadPoolExecutor(len(args.cpusets)) as pool:
        list(pool.map(worker, range(len(args.cpusets))))


if __name__ == "__main__":
    main()

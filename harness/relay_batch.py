"""Run the model-free relay development matrix. Trusted local configs only."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import time

from bench import resources as limits
from bench.verify import verify
from harness.baseline import git, settings
from harness.baseline_batch import table
from harness.common import ROOT, dump, read
from harness.function_aig import compile_case
from harness import containers, slots


def import_front(source, starts, truth, case):
    """Read only the last checkpoint of a completed, verified baseline job."""
    report = read(source / "baseline.json")
    if report["status"] != "complete" or report["case"] != case:
        raise ValueError(f"incomplete or mismatched source: {source}")
    point = report["checkpoints"][-1]
    if (not point["front"] or point.get("stopped") == "wall"
            or point["budget"] != report["config"]["checkpoints_cpu_seconds"][-1]):
        raise ValueError("missing final checkpoint")
    starts.mkdir()
    for row in point["front"]:
        name = row["file"]
        if not re.fullmatch(r"[0-9a-f]{64}\.aig", name):
            raise ValueError("invalid graph filename")
        data = (source / "graphs" / name).read_bytes()
        if hashlib.sha256(data).hexdigest() != name[:-4]:
            raise ValueError("source digest mismatch")
        result = verify(data, truth, dimensions=(case["inputs"], case["outputs"]))
        if not result["equivalent"] or any(result[k] != row[k] for k in ("ands", "depth")):
            raise ValueError("invalid source graph")
        (starts / name).write_bytes(data)
    dump(starts / "starts.json", point["front"])


def prepare(cfg, out, source):
    templates = read(ROOT / settings(ROOT / cfg["short"])["templates"])
    for name in cfg["cases"]:
        folder = out / name
        folder.mkdir()
        case = ROOT / "data/baseline" / name
        if not case.exists():
            case = ROOT / "data/relay" / name
        if not case.exists():
            case = ROOT / "data/templates" / name
        truth = table(case)
        (folder / "truth").write_bytes(truth)
        spec = read(case / "case.json")
        if source is None:
            compile_case(case, truth, templates, folder / "starts")
        else:
            job_id = f'{name}-function-{cfg["source_seed"]}'
            import_front(source / job_id, folder / "starts", truth, spec)
        yield name, spec


def build_native(out, image, resources, cpuset, flags, container):
    """Build only inside the pinned solver image; retain the exact input and ELF."""
    source = out / "relay_native.cpp"
    source.write_bytes((ROOT / "harness/relay_native.cpp").read_bytes())
    header = out / "relay_aiger.h"
    header.write_bytes((ROOT / "harness/relay_aiger.h").read_bytes())
    command = ["g++", *flags, "/build/relay_native.cpp", "-o", "/build/relay_native.so"]
    with slots.reserve(resources, cpuset):
        subprocess.run([*container, "run", "--rm", "--network=none", "--read-only",
                        "--user", f"{os.getuid()}:{os.getgid()}", *limits.docker_args(resources, cpuset),
                        "-v", f"{out}:/build", "--entrypoint", command[0], image, *command[1:]], check=True)
    return dict(command=command, header_sha256=hashlib.sha256(header.read_bytes()).hexdigest(),
                source_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
                binary_sha256=hashlib.sha256((out / "relay_native.so").read_bytes()).hexdigest())


def job(cfg, out, image, resources, cpuset, item, container, version, gate):
    name, case, seed, mode = item
    folder = out / name
    target = folder / f"{mode}-{seed}"
    target.mkdir()
    cmd = [*container, "run", "--rm", "--network=none", "--read-only",
           "-e", f"{containers.GUEST_ENV}={version}",
           "--user", f"{os.getuid()}:{os.getgid()}", *limits.docker_args(resources, cpuset)]
    if "native_flags" in cfg:
        cmd.extend(["-v", f"{out}/relay_native.so:/relay_native.so:ro"])
    for directory in ("harness", "bench"):
        cmd.extend(["-v", f"{ROOT}/{directory}:/repo/{directory}:ro"])
    cmd.extend(["-v", f"{folder}/starts:/starts:ro",
                "-v", f"{target}:/out", "-v", f"{out}/config.json:/config.json:ro",
                "-w", "/repo", "--entrypoint", "python3", image, "-B", "-m", "harness.relay_guest",
                "/config.json", mode, str(seed), str(case["depth"])])
    gate.wait()
    start = time.monotonic()
    with slots.reserve(resources, cpuset):
        data = subprocess.check_output(cmd)
    report = json.loads(data)
    report.update(seed=seed, mode=mode, cpuset=cpuset, elapsed=time.monotonic()-start, gpu=0)
    containers.validate(report["cgroup"], version, resources, cpuset)
    if report["cgroup"]["memory.events"]["oom"]:
        raise RuntimeError(f"container memory exhaustion: {target}")
    truth = (folder / "truth").read_bytes()
    for row in report["front"]:
        result = verify((target / row["file"]).read_bytes(), truth, dimensions=(case["inputs"], case["outputs"]))
        if not result["equivalent"] or any(result[k] != row[k] for k in ("ands", "depth")):
            raise ValueError((target, row, result))
        row.update(result, qualified=row["depth"] <= case["depth"])
    if "cpu_seconds" in cfg and report["cpu"] < cfg["cpu_seconds"]:
        dump(target / "incomplete.json", report)
        raise RuntimeError(f"wall cutoff before CPU budget: {target}")
    dump(target / "run.json", report)
    print(name, seed, mode, min((r["ands"] for r in report["front"] if r["depth"] <= case["depth"]), default=None),
          flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--source", type=Path, help="completed function baseline batch")
    parser.add_argument("--image", required=True)
    parser.add_argument("--cpusets", nargs="+", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--container", type=containers.command, default=["docker"],
                        help="container client command, for example 'podman --root DIR'")
    parser.add_argument("--cgroup", choices=containers.VERSIONS, default="v2", help="cgroup version of the host")
    parser.add_argument("--whole-cores", action="store_true", help="require every slot to own all threads of its cores")
    parser.add_argument("--start-gap", type=float, default=0, help="minimum seconds between container starts")
    args = parser.parse_args()
    out = args.out.resolve()
    if out.is_relative_to(ROOT):
        parser.error("output must be outside repository")
    cfg = json.loads(args.config.read_bytes())
    if ((args.source is None and "source_seed" in cfg)
            or (args.source is not None and type(cfg.get("source_seed")) is not int)):
        parser.error("--source and source_seed must be used together")
    if "cpu_seconds" in cfg and not (type(cfg["cpu_seconds"]) is int and cfg["cpu_seconds"] > 0):
        parser.error("expected positive CPU seconds")
    resources, _ = limits.load(ROOT / cfg["cpu"])
    cfg["short_flows"] = settings(ROOT / cfg["short"])["flows"]
    cfg["extra_flows"] = [f for f in settings(ROOT / cfg["long"])["flows"] if f not in cfg["short_flows"]]
    if not cfg["extra_flows"]:
        parser.error("long profile must provide at least one additional flow")
    if any(not cfg[k] or len(set(cfg[k])) != len(cfg[k]) for k in ("cases", "seeds", "profiles")):
        parser.error("expected distinct cases, seeds and profiles")
    if any(not re.fullmatch(r"[a-zA-Z0-9_-]+", name) for name in cfg["cases"]):
        parser.error("invalid case name")
    if any(type(seed) is not int for seed in cfg["seeds"]):
        parser.error("expected integer seeds")
    if any(not 0 <= cfg[k] <= 1 for k in ("restart", "headline_probability", "template_probability", "long_probability")):
        parser.error("probabilities must be in [0,1]")
    if any(type(cfg[k]) is not int or cfg[k] < 0 for k in ("targets", "divisors", "outer_literals", "growth",
                                                          "walk_steps", "abc_workers", "jobs", "seed_bits")):
        parser.error("expected nonnegative integer search parameters")
    if resources["gpus"]:
        parser.error("CPU profile required")
    if not 0 < cfg["abc_workers"] < cfg["jobs"] or cfg["jobs"] != resources["cpus"]:
        parser.error("reserve workers for ABC and exact search within the CPU profile")
    if any(cfg[k] <= 0 for k in ("wall_seconds", "flow_seconds", "targets", "divisors", "walk_steps")):
        parser.error("positive budgets and window sizes required")
    if set(cfg["profiles"]) - {"short", "mixed", "delete", "greedy", "neutral", "walk", "spread", "joint"}:
        parser.error("unknown profile")
    if "joint" in cfg["profiles"]:
        probability = cfg.get("joint_probability")
        if type(probability) not in (float, int) or not 0 <= probability <= 1 or any(
                type(cfg.get(k)) is not int or cfg[k] <= 0 for k in ("joint_windows", "joint_literals")):
            parser.error("invalid joint window settings")
    if "shared_window" in cfg:
        wide = cfg["shared_window"]
        if ("native_flags" not in cfg or cfg["profiles"] != ["joint"] or not 0 <= wide["probability"] <= 1
                or any(type(wide[k]) is not int or wide[k] <= 0 for k in ("sides", "windows"))
                or wide["windows"] > cfg["joint_windows"]):
            parser.error("invalid shared window settings")
    if "alternatives" in cfg:
        alt = cfg["alternatives"]
        if ("native_flags" not in cfg or not 0 <= alt["resume_probability"] <= 1
                or any(type(alt[k]) is not int or alt[k] < 1 for k in ("capacity", "stagnation"))
                or type(alt["depth_slack"]) is not int or not 0 <= alt["depth_slack"] <= 100000):
            parser.error("invalid alternatives settings")
    if "native_flags" in cfg:
        if set(cfg["profiles"]) - {"joint", "spread", "walk"}:
            parser.error("native backend supports joint, spread and walk only")
        if not isinstance(cfg["native_flags"], list) or not all(type(x) is str for x in cfg["native_flags"]):
            parser.error("native_flags must be compiler flags")
    if "abc_session_flows" in cfg and (type(cfg["abc_session_flows"]) is not int or cfg["abc_session_flows"] <= 0):
        parser.error("positive ABC session length required")
    if not 0 <= args.start_gap < float("inf"):
        parser.error("expected a finite nonnegative start gap")
    slots.validate_slots(resources, args.cpusets)
    if args.whole_cores:
        slots.check_whole_cores(resources, args.cpusets)
    image = containers.image_id(args.container, args.image)
    out.mkdir(mode=0o700, parents=True)
    dump(out / "config.json", cfg)
    gate = containers.StartGate(args.start_gap)
    build = None
    if "native_flags" in cfg:
        gate.wait()
        build = build_native(out, image, resources, args.cpusets[0], cfg["native_flags"], args.container)
    dump(out / "batch.json", dict(config=cfg, native=build, image=image, resources=resources, cpusets=args.cpusets,
                                  container=args.container, cgroup=args.cgroup,
                                  whole_cores=args.whole_cores, start_gap=args.start_gap,
                                  commit=git("rev-parse", "HEAD"), dirty=bool(git("status", "--porcelain")),
                                  host=platform.node(), source=str(args.source) if args.source else None))
    cases = list(prepare(cfg, out, args.source))
    jobs = [(name, case, seed, mode) for seed in cfg["seeds"] for name, case in cases for mode in cfg["profiles"]]


    def worker(i):
        for item in jobs[i::len(args.cpusets)]:
            job(cfg, out, image, resources, args.cpusets[i], item, args.container, args.cgroup, gate)

    with ThreadPoolExecutor(len(args.cpusets)) as pool:
        list(pool.map(worker, range(len(args.cpusets))))


if __name__ == "__main__":
    main()

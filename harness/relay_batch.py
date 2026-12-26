"""Run the model-free relay development matrix. Trusted local configs only."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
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
from harness import containers, pool as pools, relay_engine, relay_shallow, slots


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
        case = next((path for group in ("baseline", "relay", "templates")
                     if (path := ROOT / "data" / group / name).exists()), None)
        if case is None:
            raise ValueError(f"unknown case {name}")
        truth = table(case)
        (folder / "truth").write_bytes(truth)
        spec = read(case / "case.json")
        if source is None:
            compile_case(case, truth, templates, folder / "starts")
        else:
            job_id = f'{name}-function-{cfg["source_seed"]}'
            import_front(source / job_id, folder / "starts", truth, spec)
        yield name, spec


def compile_native(out, image, resources, cpuset, command, container, shared):
    """Run a compiler command inside the pinned solver image, with the batch folder at /build."""
    with nullcontext() if shared else slots.reserve(resources, cpuset):
        subprocess.run([*container, "run", "--rm", "--network=none", "--read-only",
                        "--user", f"{os.getuid()}:{os.getgid()}", *limits.docker_args(resources, cpuset),
                        "-v", f"{out}:/build", "--entrypoint", command[0], image, *command[1:]], check=True)


def build_engine(out, image, resources, cpuset, engine, container, shared):
    """Fetch the pinned commit of the CPU search on the host and build it like the native parts."""
    sources = relay_engine.fetch(engine, out / "aig_source")
    command = relay_engine.command(engine, sources, "/build/aig_source", "/build/aig_search")
    compile_native(out, image, resources, cpuset, command, container, shared)
    return dict(command=command, repository=engine["repository"], commit=engine["commit"],
                binary_sha256=hashlib.sha256((out / "aig_search").read_bytes()).hexdigest())


def build_native(out, image, resources, cpuset, flags, container, *, root=ROOT, shared=False,
                 source="relay_native.cpp", headers=("relay_aiger.h",), binary="relay_native.so"):
    """Build on this host inside the pinned solver image; retain the exact input and ELF."""
    for name in (source, *headers):
        (out / name).write_bytes((root / "harness" / name).read_bytes())
    command = ["g++", *flags, f"/build/{source}", "-o", f"/build/{binary}"]
    compile_native(out, image, resources, cpuset, command, container, shared)
    parts = [("source", source), ("binary", binary), *(("header", name) for name in headers)]
    return dict(command=command, **{f"{part}_sha256": hashlib.sha256((out / name).read_bytes()).hexdigest()
                                    for part, name in parts})


def job(cfg, out, image, resources, cpuset, item, container, version, gate, *, root=ROOT, shared=False):
    """With shared=True the batch already holds the locks of every CPU in cpuset."""
    name, case, seed, mode = item
    folder = out / name
    target = folder / f"{mode}-{seed}"
    target.mkdir()
    cmd = [*container, "run", "--rm", "--network=none", "--read-only",
           "-e", f"{containers.GUEST_ENV}={version}",
           "--user", f"{os.getuid()}:{os.getgid()}", *limits.docker_args(resources, cpuset)]
    if "native_flags" in cfg:
        cmd.extend(["-v", f"{out}/relay_native.so:/relay_native.so:ro"])
    if "shallow" in cfg:
        cmd.extend(["-v", f"{out}/relay_shallow:{relay_shallow.ENGINE}:ro"])
    if "engine" in cfg:
        cmd.extend(["-v", f"{out}/aig_search:{relay_engine.BINARY}:ro"])
    for directory in ("harness", "bench"):
        cmd.extend(["-v", f"{root}/{directory}:/repo/{directory}:ro"])
    cmd.extend(["-v", f"{folder}/starts:/starts:ro",
                "-v", f"{target}:/out", "-v", f"{out}/config.json:/config.json:ro",
                "-w", "/repo", "--entrypoint", "python3", image, "-B", "-m",
                "harness.relay_shallow" if "shallow" in cfg else "harness.relay_guest",
                "/config.json", mode, str(seed), str(case["depth"])])
    gate.wait()
    start = time.monotonic()
    with nullcontext() if shared else slots.reserve(resources, cpuset):
        data = subprocess.check_output(cmd)
    report = json.loads(data)
    report.update(seed=seed, mode=mode, cpuset=cpuset, elapsed=time.monotonic()-start, gpu=0,
                  mean_cores=report["cpu"] / report["wall"])
    containers.validate(report["cgroup"], version, resources, cpuset, shared=shared)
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
          f'cpu {report["cpu"]:.1f} s, wall {report["wall"]:.1f} s, {report["mean_cores"]:.2f} cores', flush=True)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--source", type=Path, help="completed function baseline batch")
    parser.add_argument("--image", required=True)
    where = parser.add_mutually_exclusive_group(required=True)
    where.add_argument("--cpusets", nargs="+", help="one dedicated CPU slot per concurrent search")
    where.add_argument("--pool", type=Path, help="JSON file of a shared CPU pool, see harness/pool.py")
    parser.add_argument("--versions", nargs="+", metavar="LABEL=CHECKOUT",
                        help="with --pool: interleave the guest code of several checkouts, one batch per label in OUT")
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
    required = {"cpu", "short", "long", "cases", "seeds", "profiles", "restart", "headline_probability",
                "template_probability", "long_probability", "targets", "divisors", "outer_literals", "growth",
                "walk_steps", "abc_workers", "jobs", "seed_bits", "wall_seconds", "flow_seconds"}
    if missing := required.difference(cfg):
        parser.error(f"missing relay settings: {sorted(missing)}")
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
    if not cfg["abc_workers"] < cfg["jobs"] or cfg["jobs"] != resources["cpus"]:
        parser.error("reserve a worker for exact search within the CPU profile")
    if not cfg["abc_workers"] and {"short", "mixed"} & set(cfg["profiles"]):
        parser.error("short and mixed run ABC flows on every worker")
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
        if ("native_flags" not in cfg or cfg["profiles"] != ["joint"] or not isinstance(wide, dict)
                or type(wide.get("probability")) not in (float, int) or not 0 <= wide["probability"] <= 1
                or any(type(wide.get(k)) is not int or wide[k] <= 0 for k in ("sides", "windows", "gain_checks"))
                or wide["windows"] > cfg["joint_windows"]):
            parser.error("invalid shared window settings")
    if "alternatives" in cfg:
        alt = cfg["alternatives"]
        if ("native_flags" not in cfg or not isinstance(alt, dict)
                or type(alt.get("resume_probability")) not in (float, int) or not 0 <= alt["resume_probability"] <= 1
                or any(type(alt.get(k)) is not int or alt[k] < 1 for k in ("capacity", "stagnation"))
                or type(alt.get("depth_slack")) is not int or not 0 <= alt["depth_slack"] <= 100000):
            parser.error("invalid alternatives settings")
    if "native_flags" in cfg:
        if set(cfg["profiles"]) - {"joint", "spread", "walk"}:
            parser.error("native backend supports joint, spread and walk only")
        if not isinstance(cfg["native_flags"], list) or not all(type(x) is str for x in cfg["native_flags"]):
            parser.error("native_flags must be compiler flags")
    if "abc_session_flows" in cfg and (type(cfg["abc_session_flows"]) is not int or cfg["abc_session_flows"] <= 0):
        parser.error("positive ABC session length required")
    if "shallow" in cfg:
        try:
            relay_shallow.check(cfg)
        except (KeyError, TypeError, ValueError) as error:
            parser.error(f"invalid shallow settings: {error}")
    elif "engine" in cfg:
        parser.error("the engine runs in a cpu stage of the shallow schedule")
    if not 0 <= args.start_gap < float("inf"):
        parser.error("expected a finite nonnegative start gap")
    pool = None
    versions = {}
    if args.pool:
        if args.whole_cores:
            parser.error("a pool always needs whole cores")
        if "cpu_seconds" not in cfg:
            parser.error("a pool needs a CPU budget; wall time depends on the other searches")
        pool = pools.load(args.pool, resources)
        for item in args.versions or []:
            label, _, path = item.partition("=")
            if not re.fullmatch(r"[a-zA-Z0-9_-]+", label) or label in versions or not path:
                parser.error("expected distinct LABEL=CHECKOUT versions")
            versions[label] = Path(path).resolve()
            try:
                top = git("rev-parse", "--show-toplevel", root=versions[label])
            except subprocess.CalledProcessError:
                top = None
            # Inside another repository the recorded commit would be the wrong one.
            if top != str(versions[label]) or not (versions[label] / "harness/relay_guest.py").is_file():
                parser.error(f"expected the top of a git checkout: {path}")
    else:
        if args.versions:
            parser.error("--versions needs --pool")
        slots.validate_slots(resources, args.cpusets)
        for cpuset in args.cpusets if args.whole_cores else []:
            slots.check_whole_cores(cpuset)
    image = containers.image_id(args.container, args.image)
    batches = {out / label: root for label, root in versions.items()} or {out: ROOT}
    gate = containers.StartGate(args.start_gap)

    engines = {}
    if "native_flags" in cfg:
        engines["native"] = cfg["native_flags"], {}
    if "shallow" in cfg:
        engines["shallow"] = cfg["shallow"]["flags"], dict(source="relay_shallow.cpp", headers=(),
                                                           binary="relay_shallow")

    def build(entry):
        folder, root = entry
        done = {}
        cpus = pool["cpus"] if pool else args.cpusets[0]
        if "engine" in cfg:
            gate.wait()
            done["engine"] = build_engine(folder, image, resources, cpus, cfg["engine"], args.container, bool(pool))
        for name, (flags, options) in engines.items():
            gate.wait()
            done[name] = build_native(folder, image, resources, cpus, flags,
                                      args.container, root=root, shared=bool(pool), **options)
        return done

    with pools.share(pool) if pool else nullcontext():
        out.mkdir(mode=0o700, parents=True)
        for folder in batches:
            folder.mkdir(exist_ok=True)
        builds = [{}] * len(batches)
        if engines or "engine" in cfg:
            builds = pools.run(pool, build, batches.items()) if pool else [build((out, ROOT))]
        for (folder, root), built in zip(batches.items(), builds):
            dump(folder / "config.json", cfg)
            dump(folder / "batch.json", dict(
                config=cfg, native=built.get("native"), shallow=built.get("shallow"), engine=built.get("engine"),
                image=image, resources=resources, cpusets=args.cpusets, pool=pool,
                container=args.container, cgroup=args.cgroup, whole_cores=args.whole_cores, start_gap=args.start_gap,
                commit=git("rev-parse", "HEAD", root=root), dirty=bool(git("status", "--porcelain", root=root)),
                runner_commit=git("rev-parse", "HEAD"), host=platform.node(),
                source=str(args.source) if args.source else None))
            cases = list(prepare(cfg, folder, args.source))
        jobs = [(name, case, seed, mode) for seed in cfg["seeds"] for name, case in cases for mode in cfg["profiles"]]

        def pooled(entry):
            (folder, root), item = entry
            return job(cfg, folder, image, resources, pool["cpus"], item, args.container, args.cgroup, gate,
                       root=root, shared=True)

        def pinned(i):
            return [job(cfg, out, image, resources, args.cpusets[i], item, args.container, args.cgroup, gate)
                    for item in jobs[i::len(args.cpusets)]]

        start = time.monotonic()
        if pool:
            reports = pools.run(pool, pooled, pools.interleave(jobs, list(batches.items())))
        else:
            with ThreadPoolExecutor(len(args.cpusets)) as executor:
                reports = sum(executor.map(pinned, range(len(args.cpusets))), [])
        cpus = len(slots.cores(pool["cpus"])) if pool else sum(len(slots.cores(c)) for c in args.cpusets)
        summary = pools.throughput(reports, time.monotonic() - start, cpus)
        dump(out / "throughput.json", summary)
        print(json.dumps(summary))


if __name__ == "__main__":
    main()

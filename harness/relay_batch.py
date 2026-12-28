"""Run the model-free relay development matrix. Trusted local configs only."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import time

from bench import resources as limits
from bench.verify import verify
from harness.baseline import git, settings
from harness.baseline_batch import table
from harness.common import ROOT, dump, read
from harness.function_aig import compile_case
from harness import containers, pool as pools, relay_engine, relay_native, relay_shallow, slots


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


def compiled(name, folder, templates, data=None):
    """Write the truth table and the starts of a case. Return its record and the CPU seconds of the
    translation, child processes included. data is a folder with cases that are not in the repository."""
    folder.mkdir()
    groups = [ROOT / "data" / group for group in ("baseline", "relay", "templates")] + ([data] if data else [])
    found = [group / name for group in groups if (group / name).exists()]
    if len(found) != 1:
        raise ValueError(f"unknown or ambiguous case {name}")
    truth = table(found[0])
    (folder / "truth").write_bytes(truth)
    if templates is None:
        return found[0], None
    before = os.times()
    compile_case(found[0], truth, templates, folder / "starts")
    return found[0], sum(os.times()[:4]) - sum(before[:4])


def prepare(cfg, out, source, data=None):
    """Yield every case with its record. With charge_compile the translation counts towards cpu_seconds:
    the case gets its own config.json, whose budget is smaller by the CPU seconds that it took."""
    templates = read(ROOT / settings(ROOT / cfg["short"])["templates"])
    for name in cfg["cases"]:
        folder = out / name
        case, seconds = compiled(name, folder, templates if source is None else None, data)
        truth = (folder / "truth").read_bytes()
        spec = read(case / "case.json")
        if cfg.get("charge_compile"):
            left = cfg["cpu_seconds"] - math.ceil(seconds)
            if left <= 0:
                raise ValueError(f"{name}: the translation took the whole budget, {seconds:.0f} CPU s")
            dump(folder / "config.json", cfg | dict(cpu_seconds=left, compile_cpu_seconds=round(seconds, 2)))
        if source is not None:
            job_id = f'{name}-function-{cfg["source_seed"]}'
            import_front(source / job_id, folder / "starts", truth, spec)
        yield name, spec


def compile_native(out, image, resources, cpuset, command, container, shared):
    """Run a compiler command inside the pinned solver image, with the batch folder at /build."""
    with nullcontext() if shared else slots.reserve(resources, cpuset):
        subprocess.run([*container, "run", "--rm", "--network=none", "--read-only",
                        "--user", f"{os.getuid()}:{os.getgid()}", *limits.docker_args(resources, cpuset),
                        "-v", f"{out}:/build", "--entrypoint", command[0], image, *command[1:]], check=True)


def build_engine(out, image, resources, cpuset, engine, container, shared, gate):
    """Fetch the pinned commit of the CPU search on the host and build it like the native parts."""
    sources = relay_engine.fetch(engine, out / "aig_source")
    command = relay_engine.command(engine, sources, "/build/aig_source", "/build/aig_search")
    gate.wait()
    compile_native(out, image, resources, cpuset, command, container, shared)
    return dict(command=command, repository=engine["repository"], commit=engine["commit"],
                binary_sha256=hashlib.sha256((out / "aig_search").read_bytes()).hexdigest())


def build_native(out, image, resources, cpuset, flags, container, *, root=ROOT, shared=False,
                 source="relay_native.cpp", headers=("relay_aiger.h", "relay_walk.h"), binary="relay_native.so"):
    """Build on this host inside the pinned solver image; retain the exact input and ELF."""
    # An older checkout may lack a later header.
    headers = [name for name in headers if (root / "harness" / name).exists()]
    for name in (source, *headers):
        (out / name).write_bytes((root / "harness" / name).read_bytes())
    command = ["g++", *flags, f"/build/{source}", "-o", f"/build/{binary}"]
    compile_native(out, image, resources, cpuset, command, container, shared)
    parts = [("source", source), ("binary", binary), *((name, name) for name in headers)]
    return dict(command=command, **{f"{part}_sha256": hashlib.sha256((out / name).read_bytes()).hexdigest()
                                    for part, name in parts})


def job(cfg, out, image, resources, cpuset, item, container, version, gate, *, root=ROOT, shared=False):
    """With shared=True the batch already holds the locks of every CPU in cpuset."""
    name, case, seed, mode = item
    folder = out / name
    own = (folder if cfg.get("charge_compile") else out) / "config.json"
    if cfg.get("charge_compile"):
        cfg = read(own)
    target = folder / f"{mode}-{seed}"
    target.mkdir()
    cmd = [*container, "run", "--rm", "--network=none", "--read-only",
           "-e", f"{containers.GUEST_ENV}={version}",
           "--user", f"{os.getuid()}:{os.getgid()}", *limits.docker_args(resources, cpuset)]
    if "native_flags" in cfg:
        cmd.extend(["-v", f"{out}/relay_native.so:/relay_native.so:ro"])
    if (out / "abc").exists():
        cmd.extend(["-v", f"{out}/abc:/opt/eda/bin/abc:ro"])
    if "shallow" in cfg:
        cmd.extend(["-v", f"{out}/relay_shallow:{relay_shallow.ENGINE}:ro"])
    if "engine" in cfg:
        cmd.extend(["-v", f"{out}/aig_search:{relay_engine.BINARY}:ro"])
    for directory in ("harness", "bench"):
        cmd.extend(["-v", f"{root}/{directory}:/repo/{directory}:ro"])
    cmd.extend(["-v", f"{folder}/starts:/starts:ro",
                "-v", f"{target}:/out", "-v", f"{own}:/config.json:ro",
                "-w", "/repo", "--entrypoint", "python3", image, "-B", "-m",
                "harness.relay_shallow" if "shallow" in cfg else "harness.relay_guest",
                "/config.json", mode, str(seed), str(case["depth"])])
    gate.wait()
    start = time.monotonic()
    with nullcontext() if shared else slots.reserve(resources, cpuset):
        data = subprocess.check_output(cmd)
    report = json.loads(data)
    if cfg.get("charge_compile"):
        report["compile_cpu_seconds"] = cfg["compile_cpu_seconds"]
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
    parser.add_argument("--data", type=Path, help="folder with further cases that are not in the repository")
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
    parser.add_argument("--abc", type=Path, help="ABC binary built in the same image, used instead of the image's own")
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
    if type(cfg.get("charge_compile", False)) is not bool or cfg.get("charge_compile") and (
            args.source or "cpu_seconds" not in cfg):
        parser.error("charge_compile is true or false and needs cpu_seconds and no --source")
    if args.data and not args.data.is_dir():
        parser.error("--data must be a folder")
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
    # A schedule with other stages may leave all resynthesis to them.
    if cfg["abc_workers"] > cfg["jobs"] - ("shallow" not in cfg) or cfg["jobs"] != resources["cpus"]:
        parser.error("reserve a worker for exact search within the CPU profile")
    if not cfg["abc_workers"] and {"short", "mixed"} & set(cfg["profiles"]):
        parser.error("short and mixed run ABC flows on every worker")
    if "abc_quota" in cfg:
        quota = cfg["abc_quota"]
        if (not isinstance(quota, dict) or quota.keys() != {"flows", "workers"} or "alternatives" in cfg
                or set(cfg["profiles"]) & {"short", "mixed"}
                or any(type(v) is not int for v in quota.values()) or quota["flows"] < 1
                or not 0 <= quota["workers"] <= cfg["jobs"]):
            parser.error("abc_quota needs positive flows, at most jobs workers and a profile with resynthesis, "
                         "and does not work with alternatives")
    if "spread_power" in cfg and (type(cfg["spread_power"]) not in (int, float) or not 0 <= cfg["spread_power"] <= 10):
        parser.error("spread_power must be in [0,10]")
    if "abc_late" in cfg:
        late = cfg["abc_late"]
        if ("shallow" not in cfg or not isinstance(late, dict) or late.keys() != {"cpu_seconds", "workers"}
                or type(late["cpu_seconds"]) not in (int, float) or not 0 < late["cpu_seconds"] < float("inf")
                or type(late["workers"]) is not int or not 0 <= late["workers"] <= cfg["jobs"]):
            parser.error("abc_late needs a shallow schedule, positive cpu_seconds and at most jobs workers")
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
    if "walk" in cfg:
        try:
            relay_native.check_walk(cfg)
        except (AttributeError, TypeError, ValueError) as error:
            parser.error(f"invalid walk settings: {error}")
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
            done["engine"] = build_engine(folder, image, resources, cpus, cfg["engine"], args.container,
                                          bool(pool), gate)
        for name, (flags, options) in engines.items():
            gate.wait()
            done[name] = build_native(folder, image, resources, cpus, flags,
                                      args.container, root=root, shared=bool(pool), **options)
        return done

    with pools.share(pool) if pool else nullcontext():
        out.mkdir(mode=0o700, parents=True)
        for folder in batches:
            folder.mkdir(exist_ok=True)
            if args.abc:
                shutil.copy(args.abc, folder / "abc")
        builds = [{}] * len(batches)
        if engines or "engine" in cfg:
            builds = pools.run(pool, build, batches.items()) if pool else [build((out, ROOT))]
        for (folder, root), built in zip(batches.items(), builds):
            dump(folder / "config.json", cfg)
            dump(folder / "batch.json", dict(
                config=cfg, native=built.get("native"), shallow=built.get("shallow"), engine=built.get("engine"),
                abc_sha256=hashlib.sha256((folder / "abc").read_bytes()).hexdigest() if args.abc else None,
                image=image, resources=resources, cpusets=args.cpusets, pool=pool,
                container=args.container, cgroup=args.cgroup, whole_cores=args.whole_cores, start_gap=args.start_gap,
                commit=git("rev-parse", "HEAD", root=root), dirty=bool(git("status", "--porcelain", root=root)),
                runner_commit=git("rev-parse", "HEAD"), host=platform.node(),
                source=str(args.source) if args.source else None,
                data=str(args.data.resolve()) if args.data else None))
            cases = list(prepare(cfg, folder, args.source, args.data))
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

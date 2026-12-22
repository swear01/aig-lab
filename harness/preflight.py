"""Freeze reviewed inputs, then test the image without invoking a model."""

import json
from pathlib import Path
import platform
import subprocess
import sys
import time

from bench import run
from bench.verify import verify
from harness import billing, identity, slots, smoke
from harness.common import ROOT, SUBMISSION_POLICY, dump, fingerprint, read

REFERENCES = [
    "docs/proposal.md#內圈｜Function → AIG",
    "docs/protocol.md#工作次序",
    "docs/protocol.md#發題前檢查",
    "docs/protocol.md#發題契約",
    "docs/protocol.md#獨立判定",
    "docs/environment.md#只隔離內圈",
    "docs/environment.md#執行與驗收",
    "docs/notes.md#Gotchas",
]

FUNCTION_CHECK = r"""
import hashlib, json, os
from pathlib import Path
from function import f

assert not Path('/var/run/docker.sock').exists()
assert not Path('/work/earlier').exists() and not Path('/work/previous.py').exists()
assert not any(k.startswith('AIG_') for k in os.environ)
assert {p.name for p in Path('/task').iterdir()} == {'task.txt','case.json','function.py'}
assert Path('/opt/eda/README.txt').is_file()
Path('earlier').touch()
spec = json.loads(Path('/task/case.json').read_bytes())
def calc(x):
    if 'fields' not in spec:
        return f(x)
    args = []
    for n in spec['fields']:
        x, field = divmod(x, 1 << n)
        args.append(field)
    return f(*args)
values = [calc(i) for i in range(1 << spec['inputs'])]
assert all(type(v) is int and 0 <= v < (1 << spec['outputs']) for v in values)
rows = [bytes(48 + ((x >> bit) & 1) for x in reversed(values)) for bit in range(spec['outputs'])]
print(hashlib.sha256(b'\n'.join(rows)).hexdigest())
"""

TOOL_CHECK = """
import subprocess, sys
from pathlib import Path
assert not Path('/work/earlier').exists()
Path('f.v').write_text('module top(input a,input b,output y); assign y=a&b; endmodule')
subprocess.run(['yosys','-q','-p','read_verilog f.v; synth -top top; aigmap; write_aiger f.aig'],
               check=True, capture_output=True)
subprocess.run(['abc','-c','read_aiger f.aig; strash; balance; rewrite; write_aiger g.aig'],
               check=True, capture_output=True)
"""


GPU_CHECK = """
import ctypes
driver = ctypes.CDLL('libcuda.so.1')
if driver.cuInit(0) != 0:
    raise RuntimeError('CUDA initialization failed')
count = ctypes.c_int()
if driver.cuDeviceGetCount(ctypes.byref(count)) != 0 or count.value != {devices}:
    raise RuntimeError('unexpected CUDA device count')
Path('flow.txt').write_text('read g.aig\\nstats\\nwrite checked.aig\\n')
subprocess.run(['aig', '-f', 'flow.txt'], check=True, capture_output=True)
"""


def tool_probe(profile):
    graph = "g.aig"
    code = TOOL_CHECK
    if profile["gpus"]:
        code += GPU_CHECK.format(devices=len(profile["gpus"]))
        graph = "checked.aig"
    return code + f"sys.stdout.buffer.write(Path({graph!r}).read_bytes())"


def check_interpreter(cfg):
    """The harness must run on the configured interpreter, whatever PATH the launcher had."""
    if sys.executable != cfg["python"]:
        raise ValueError(f"harness runs on {sys.executable}; start it with {cfg['python']}")


def manifest_ids(manifest):
    """Image IDs a build manifest names: the local ID of a store build, or both IDs of an archive build."""
    ids = [manifest["id"]] if "id" in manifest else manifest["image"]["daemon_ids"]
    if not ids:
        raise ValueError("tool manifest names no image")
    return ids


def freeze_cases(root, cfg, source, truth_dir, refs):
    cases = {c["id"]: c for c in map(json.loads, (source / "cases.jsonl").read_text().splitlines())}
    records = []
    forbidden = [str(root), str(source.resolve()), str(truth_dir), str(ROOT), str(Path.home()), *cases]
    for case in cfg["order"]:
        record = cases[case]
        folder = root / "cases" / case
        folder.mkdir(parents=True)
        report = {"artifacts": {}}
        spec = run.stage_task(source / "cases" / case, folder, report)
        if spec != record["case"] or spec["depth"] != cfg["depth"] or report["artifacts"] != record["artifacts"]:
            raise ValueError(f"{case}: reviewed task or depth mismatch")
        text = "\n".join([json.dumps(cfg["environment"], ensure_ascii=False), json.dumps(cfg["task_text"]), *((folder / "task" / name).read_text()
                                               for name in run.PUBLIC_FILES)])
        if any(marker in text for marker in forbidden):
            raise ValueError("private marker in public task or tool description")
        truth = run.read_file(truth_dir / (case + ".truth"), run.MAX_TRUTH)
        if run.digest(truth) != record["truth_sha256"]:
            raise ValueError(f"{case}: wrong truth table")
        run.preflight(folder, spec, report, truth)
        # Reference ANDs per depth limit stay in this private record; the solver never sees them.
        areas = refs.get(case, {})
        if str(cfg["depth"]) not in areas or not all(type(r) is int and r >= 0 for r in areas.values()):
            raise ValueError(f"{case}: missing reference AND for depth {cfg['depth']}")
        records.append(dict(record, references=areas))
    if len({r["normalized_truth_sha256"] for r in records}) != len(records):
        raise ValueError("duplicate truth tables")
    (root / "cases.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    return records


def check_image(root, batch, records, profile):
    cpuset = batch["cpusets"][0]
    checks = {"cases": {}, "versions": {}}
    image = batch["identity"]["daemon_id"]
    docker, limits = run.local_docker(root, checks, image, ROOT / batch["resources"], cpuset)
    if checks["versions"]["image_id"] != image or checks["resources"]["profile"] != profile:
        raise ValueError("image or resources changed")

    def probe(folder, code):
        (folder / "solver.py").write_text(code)
        deadline = time.monotonic() + batch["preflight_seconds"]
        if run.run_solver(docker, limits, folder, image, deadline):
            raise RuntimeError(f"container preflight failed in {folder.name}")
        return (folder / "solver.stdout").read_bytes()

    cpu = batch["gpu"] == "none"
    if cpu != (profile["gpus"] == []):
        raise ValueError("GPU selection does not match the resource profile")
    with slots.reserve(profile, cpuset, **({"cpu_layout": batch["cpu_layout"]} if cpu else {})):
        for record in records:
            folder = root / "cases" / record["id"]
            if probe(folder, FUNCTION_CHECK).decode().strip() != record["normalized_truth_sha256"]:
                raise ValueError("function failed in container")
            checks["cases"][record["id"]] = record["input_count"]
        graph = probe(folder, tool_probe(profile))
        if not verify(graph, b"1000")["equivalent"] or verify(graph, b"0111")["equivalent"]:
            raise ValueError("ABC/Yosys round trip failed")
    checks["binary_abc_yosys_positive_negative"] = True
    checks["reset"] = True
    return checks


def freeze(args, cfg, work, *, fleet_cache=None):
    """Build the batch record from the current code and inputs, staging cases under work."""
    if subprocess.check_output(["git", "-C", str(ROOT), "status", "--porcelain", "--", "bench", "harness", "configs"],
                               text=True):
        raise ValueError("uncommitted changes in bench, harness or configs")
    cpu = cfg["gpu"] == "none"
    if cpu and not cfg.get("cpu_layout"):
        raise ValueError("CPU-only batch requires a CPU layout")
    batch = dict(cfg, mode="development", submission_policy=SUBMISSION_POLICY,
                 id=args.out.name, config=str(args.config.resolve().relative_to(ROOT)),
                 references=REFERENCES, source=fingerprint(args.config, cfg),
                 gpu_status=None if cpu else slots.gpu_status(timeout=cfg["gpu_query_seconds"]),
                 host_verifier_python=sys.version, host_python=sys.executable,
                 cpu=platform.machine(), argv=sys.argv)
    if cpu:
        batch["references"] = [*REFERENCES, "docs/protocol.md#混合核心-cpu-專組",
                               "docs/environment.md#混合核心-cpu-專組"]
    if "scheduling" in batch:
        batch["references"] = [*REFERENCES, "docs/proposal.md#實驗", "docs/protocol.md#環境與模型",
                               "docs/environment.md#flash-共用運算槽"]
    batch["harness_commit"] = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"],
                                                      text=True).strip()
    batch["clients"] = {client: subprocess.check_output([client, "--version"], text=True,
                        timeout=cfg["preflight_seconds"]).strip()
                        for client in {model["adapter"] for model in cfg["models"].values()}}
    batch["cpu_model"] = next((line.split(":", 1)[1].strip()
                               for line in Path("/proc/cpuinfo").read_text().splitlines()
                               if line.startswith("model name")), None)
    refs = read(args.references)
    batch["reference_areas"] = dict(sha256=run.digest(args.references.read_bytes()),
                                    rule=refs["rule"], source=refs["source"])
    records = freeze_cases(work, batch, args.inputs, args.truth_dir, refs["references"])
    batch["cases_sha256"] = run.digest((work / "cases.jsonl").read_bytes())
    # API billing must use the expected organization's key; a mismatch stops the batch here.
    batch["billing"] = {key: billing.choose(model) for key, model in cfg["models"].items()}
    batch["tool_manifest"] = read(args.manifest)
    docker = ["docker", "--config", str(work / ".docker"), "--host", run.docker_endpoint()]
    if fleet_cache is None:
        batch["identity"] = identity.verify_image(docker, cfg["image"])
    else:
        # A local, private cache only for this study. Docker content IDs are immutable.
        import fcntl
        with (fleet_cache.parent/".image.lock").open("a") as cache_lock:
            fcntl.flock(cache_lock, fcntl.LOCK_EX)
            if not fleet_cache.exists():
                dump(fleet_cache, identity.verify_image(docker, cfg["image"]))
            proof = read(fleet_cache)
        actual = run.image_id(docker, proof["daemon_id"])
        if actual not in cfg["image"]["daemon_ids"] or actual != proof["daemon_id"] or any(
                proof[k] != cfg["image"][k] for k in ("layers", "config_digest")):
            raise ValueError("invalid study image receipt")
        batch["identity"] = proof
    if not set(manifest_ids(batch["tool_manifest"])) <= set(cfg["image"]["daemon_ids"]):
        raise ValueError("tool manifest image mismatch")
    if getattr(args, "continue_from", None):
        from harness import cpu_rollover
        batch["predecessor"] = cpu_rollover.freeze(args.continue_from, batch)
    return batch, records


def prepare(args, cfg, profile):
    root = args.out
    batch, records = freeze(args, cfg, root)
    batch["smoke"] = smoke.plan(root, batch)
    dump(root / "batch.json", batch)
    checks = check_image(root, batch, records, profile)
    checks["batch"] = run.digest((root / "batch.json").read_bytes())
    dump(root / "checks.json", checks)
    return batch

"""Offline single-candidate development runner. See README for the CLI."""

import argparse
from contextlib import contextmanager
import hashlib
import io
import json
import math
import os
from pathlib import Path
import resource
import stat
import subprocess
import sys
import time
import uuid
import zipfile

from bench import resources
from bench.verify import MAX_INPUTS, MAX_TRUTH, truth_rows, verify

PUBLIC_FILES = ("task.txt", "function.py", "case.json")
MAX_SOURCE = 1024 * 1024
MAX_AIGER = 8 * 1024 * 1024
ROOT = Path(__file__).resolve().parent.parent
SOLVER_BOOT = """\
import io
from pathlib import Path
import runpy
import sys
import zipfile

with zipfile.ZipFile(io.BytesIO(sys.stdin.buffer.read())) as archive:
    for name in ('task.txt', 'function.py', 'case.json'):
        (Path('/task') / name).write_bytes(archive.read(name))
    if Path('solver.py').is_file():
        Path('solver.py').replace('previous.py')
    Path('solver.py').write_bytes(archive.read('solver.py'))
sys.path[:0] = ['/work', '/task']
runpy.run_path('solver.py', run_name='__main__')
"""


def require_file(path):
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"expected a regular input file: {path}")


def read_file(path, limit):
    require_file(path)
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("input exceeds size limit")
    return data


def digest(data):
    return hashlib.sha256(data).hexdigest()


def save(out, name, data, report):
    (out / name).write_bytes(data)
    report["artifacts"][name] = digest(data)


def dimensions(case):
    limits = {"inputs": range(MAX_INPUTS + 1), "outputs": range(1, 257), "depth": range(100001)}
    if (not isinstance(case, dict) or case.keys() - {"fields"} != limits.keys()
            or any(type(case[k]) is not int or case[k] not in limits[k] for k in limits)):
        raise ValueError(f"case.json requires inputs (0–{MAX_INPUTS}), outputs (1–256), depth (0–100000)")
    if case["outputs"] * ((1 << case["inputs"]) + 1) > MAX_TRUTH:
        raise ValueError(f"case.json with {case['inputs']} inputs and {case['outputs']} outputs "
                         f"exceeds the {MAX_TRUTH >> 20} MiB truth limit")
    if "fields" in case:
        fields = case["fields"]
        if (not isinstance(fields, list) or not fields
                or any(type(width) is not int or width <= 0 for width in fields)
                or sum(fields) != case["inputs"]):
            raise ValueError("fields must be positive integer widths summing to inputs")
    return case["inputs"], case["outputs"]


def check_spec(source, truth, n, m, fields=None):
    # Only reviewed, outer-loop specifications may run on the host.
    rows = [row[::-1] for row in truth_rows(truth, n, m)]
    env = {}
    exec(compile(source, "function.py", "exec"), env)
    function = env.get("f")
    if not callable(function):
        raise ValueError("public function.py must define a callable f")
    for x in range(1 << n):
        if fields is None:
            value = function(x)
        else:
            packed = x
            args = []
            for width in fields:
                packed, field = divmod(packed, 1 << width)
                args.append(field)
            value = function(*args)
        if type(value) is not int or not 0 <= value < (1 << m):
            raise ValueError(f"public function returned an out-of-range value at input {x}")
        if any(row[x] != 48 + ((value >> i) & 1) for i, row in enumerate(rows)):
            raise ValueError(f"public function disagrees with private truth at input {x}")


def check_worker(out, stage):
    resource.setrlimit(resource.RLIMIT_AS, (1024**3, 1024**3))
    case = json.loads((out / "task/case.json").read_bytes())
    n, m = dimensions(case)
    truth = sys.stdin.buffer.read(MAX_TRUTH + 1)
    if stage == "spec":
        check_spec((out / "task/function.py").read_bytes(), truth, n, m, case.get("fields"))
        print("{}")
        return
    try:
        result = verify((out / "candidate.aiger").read_bytes(), truth, dimensions=(n, m))
    except ValueError as error:
        result = {"error": str(error)}
    except (MemoryError, RecursionError):
        result = {"undecided": "verifier resource limit"}
    print(json.dumps(result))


def checked(command, timeout, *, input_data=None):
    """Keep bounded failure details in the outer report, away from solver feedback."""
    try:
        return subprocess.run(command, input=input_data, capture_output=True, timeout=timeout, check=True)
    except subprocess.CalledProcessError as error:
        detail = error.stderr[-2000:].decode(errors="replace").strip()
        raise RuntimeError(f"{Path(command[0]).name} exited {error.returncode}: {detail}") from error


def isolated_check(out, stage, truth, timeout):
    boot = """\
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from bench.run import check_worker
check_worker(Path(sys.argv[2]), sys.argv[3])
"""
    proc = checked([sys.executable, "-I", "-B", "-c", boot, str(ROOT), str(out), stage],
                   timeout, input_data=truth)
    return json.loads(proc.stdout)


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise subprocess.TimeoutExpired("run", 0)
    return seconds


def docker_endpoint():
    # Resolve the user's selection before switching to a proxy-free CLI config.
    endpoint = os.environ.get("DOCKER_HOST")
    if not endpoint or os.environ.get("DOCKER_CONTEXT"):
        proc = checked(["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"], 5)
        endpoint = proc.stdout.decode().strip()
    if not endpoint.startswith("unix:///"):
        raise ValueError("offline execution requires a local Docker Unix socket")
    return endpoint


def image_id(docker, image):
    proc = checked([*docker, "image", "inspect", "--format", "{{json .}}", "--", image], 30)
    record = json.loads(proc.stdout)
    if record["Config"].get("Volumes"):
        raise ValueError("use a local image without declared volumes")
    return record["Id"]


def solver_input(out):
    # Transfer a fixed allowlist via stdin, without a host filesystem mount.
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w") as archive:
        for file in PUBLIC_FILES:
            archive.writestr(file, (out / "task" / file).read_bytes())
        archive.writestr("solver.py", (out / "solver.py").read_bytes())
    return payload.getvalue()


def limit_output():
    # Limit only the attached CLI's stdout/stderr files, including one overflow byte.
    limit = MAX_AIGER + 1
    resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))


@contextmanager
def container(docker, image, deadline, boot, limits):
    """limits comes from local_docker(), i.e. from a resource profile file."""
    name = "aig-lab-dev-" + uuid.uuid4().hex
    create = [*docker, "create", "-i", "--name", name, "--pull", "never",
              "--network", "none", "--read-only", "--cap-drop", "ALL",
              "--security-opt", "no-new-privileges", "--no-healthcheck", "--log-driver", "none",
              *limits, "--user", "65534:65534", "--workdir", "/work", "--env", "HOME=/work",
              "--entrypoint", "python3", image, "-I", "-B", "-c", boot]
    try:
        checked(create, remaining(deadline))
        yield name
    finally:
        primary = sys.exc_info()[1]
        try:
            cleanup = subprocess.run([*docker, "rm", "-f", "-v", name], capture_output=True,
                                     timeout=10)
            if cleanup.returncode and b"No such container" not in cleanup.stderr:
                raise RuntimeError(cleanup.stderr[-2000:].decode(errors="replace").strip())
        except (OSError, subprocess.TimeoutExpired, RuntimeError) as error:
            detail = f"container cleanup failed for {name}: {error}"
            if primary is not None:
                detail = f"{primary}\n{detail}"
            raise RuntimeError(detail) from error


def container_state(docker, name, deadline):
    state = checked([*docker, "inspect", "--format", "{{json .State}}", name], remaining(deadline))
    return json.loads(state.stdout)


def run_solver(docker, limits, out, image, deadline):
    payload = solver_input(out)
    with container(docker, image, deadline, SOLVER_BOOT, limits) as name:
        start = [*docker, "start", "-ai", name]
        with (out / "solver.stdout").open("wb") as stdout, (out / "solver.stderr").open("wb") as stderr:
            proc = subprocess.run(start, input=payload, stdout=stdout, stderr=stderr,
                                  timeout=remaining(deadline), preexec_fn=limit_output)
        if (out / "solver.stderr").stat().st_size > MAX_AIGER:
            return proc.returncode or 1
        if proc.returncode and (out / "solver.stdout").stat().st_size <= MAX_AIGER:
            info = container_state(docker, name, deadline)
            if info["Error"] or info["Status"] != "exited" or info["ExitCode"] != proc.returncode:
                raise RuntimeError("Docker failed to run the solver")
        return proc.returncode


def preflight(out, case, report, truth):
    report["truth_sha256"] = digest(truth)
    try:
        isolated_check(out, "spec", truth, 30)
    except subprocess.TimeoutExpired as error:
        raise RuntimeError("public function preflight timed out") from error
    report["input_count"] = 1 << case["inputs"]


def local_docker(out, report, image, profile_path, cpuset=None):
    """Resolve Docker, the image and container limits. Returns (docker, limits)."""
    profile, raw = resources.load(profile_path)
    limits = resources.docker_args(profile, cpuset)
    report["resources"] = {"path": str(profile_path), "sha256": digest(raw), "profile": profile,
                           "cpuset": cpuset, "docker_args": limits}
    report["docker_endpoint"] = docker_endpoint()
    docker = ["docker", "--config", str(out / ".docker"), "--host", report["docker_endpoint"]]
    report["versions"]["image_id"] = image_id(docker, image)
    return docker, limits


def judge(out, case, truth, deadline, report):
    result = isolated_check(out, "candidate", truth, remaining(deadline))
    remaining(deadline)
    report["verdict"] = result
    if "undecided" in result:
        return "undecided"
    if "error" in result:
        return "invalid_candidate"
    if not result["equivalent"]:
        return "not_equivalent"
    return "passed" if result["depth"] <= case["depth"] else "over_depth"


def evaluate(args, out, case, report):
    if args.truth is None:
        return "dry_run"
    truth = read_file(args.truth, MAX_TRUTH)
    preflight(out, case, report, truth)
    if args.dry_run:
        return "dry_run"

    if args.solver:
        docker, limits = local_docker(out, report, args.image, args.resources, args.cpuset)
    started = time.monotonic()
    deadline = started + args.timeout
    stdout = out / "solver.stdout"
    stderr = out / "solver.stderr"
    try:
        if args.solver:
            rc = run_solver(docker, limits, out, report["versions"]["image_id"], deadline)
            remaining(deadline)
            if stdout.stat().st_size > MAX_AIGER:
                return "invalid_candidate"
            if rc:
                report["solver_exit_code"] = rc
                return "solver_failed"
        try:
            data = read_file(stdout if args.solver else args.candidate, MAX_AIGER)
        except ValueError:
            return "invalid_candidate"
        save(out, "candidate.aiger", data, report)
        return judge(out, case, truth, deadline, report)
    except subprocess.TimeoutExpired:
        return "timeout"
    finally:
        report["elapsed_seconds"] = time.monotonic() - started
        stdout.unlink(missing_ok=True)
        if stderr.exists():
            report["artifacts"][stderr.name] = digest(stderr.read_bytes())


def stage_task(source, out, report):
    (out / "task").mkdir()
    for name in PUBLIC_FILES:
        save(out, f"task/{name}", read_file(source / name, MAX_SOURCE), report)
    case = json.loads((out / "task/case.json").read_bytes())
    dimensions(case)
    report["case"] = case
    return case


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", type=Path, help="directory with task.txt, function.py, case.json")
    parser.add_argument("--output", type=Path, required=True, help="new private run directory")
    parser.add_argument("--truth", type=Path, help="independent truth table, host only")
    parser.add_argument("--image", help="local Docker image or image ID (solver mode)")
    parser.add_argument("--resources", type=Path,
                        help="container resource profile, e.g. configs/resources/e0-cpu.json (solver mode)")
    parser.add_argument("--cpuset", help="host cores to pin the solver container to, e.g. 16-19")
    parser.add_argument("--timeout", type=float, help="seconds for execution and verification")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="stage the task and optionally preflight --truth")
    mode.add_argument("--candidate", type=Path, help="reverify an existing AIGER file on the host")
    mode.add_argument("--solver", type=Path, help="run a Python entry point in offline Docker")
    args = parser.parse_args()
    if not args.dry_run and args.truth is None:
        parser.error("--truth is required for execution and replay")
    if args.solver and (args.image is None or args.resources is None):
        parser.error("--solver requires explicit --image and --resources")
    if not args.dry_run and args.timeout is None:
        parser.error("--timeout is required for execution and replay")
    if args.timeout is not None and (not math.isfinite(args.timeout) or args.timeout <= 0):
        parser.error("--timeout must be positive and finite")

    out = args.output.resolve()
    try:
        out.mkdir(mode=0o700)
    except OSError as error:
        parser.exit(2, f"{error}\n")
    run_mode = "dry_run" if args.dry_run else ("solver" if args.solver else "replay")
    report = {"schema": 1, "mode": run_mode, "timeout_seconds": args.timeout, "artifacts": {},
              "versions": {"python": sys.version.split()[0],
                           "runner_sha256": digest(Path(__file__).read_bytes()),
                           "resources_sha256": digest((ROOT / "bench/resources.py").read_bytes()),
                           "verifier_sha256": digest((ROOT / "bench/verify.py").read_bytes())}}
    try:
        for path in (args.truth, args.solver, args.candidate):
            if path is not None:
                require_file(path)
        case = stage_task(args.case, out, report)
        if args.solver:
            save(out, "solver.py", read_file(args.solver, MAX_SOURCE), report)
        report["status"] = evaluate(args, out, case, report)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        report.update(status="infrastructure_error", error=str(error))
    (out / "run.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(report["status"])
    if report["status"] in ("passed", "dry_run"):
        return 0
    return 2 if report["status"] == "infrastructure_error" else 1


if __name__ == "__main__":
    sys.exit(main())

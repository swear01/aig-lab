"""Per-host reservations and cgroup v2 measurements for the solver container."""

from contextlib import contextmanager, ExitStack
import csv
import fcntl
from fractions import Fraction
import json
import math
import os
from pathlib import Path
import subprocess

from bench import resources, run


LOCK_ROOT = Path("/var/tmp/aig-lab/.locks")


def _cores(cpuset, size):
    if not isinstance(cpuset, str) or not resources.CPUSET.fullmatch(cpuset):
        raise ValueError(f"invalid cpuset {cpuset!r}")
    cores = set()
    for part in cpuset.split(","):
        start, _, end = part.partition("-")
        span = range(int(start), int(end or start) + 1)
        if not span or len(span) > size or not cores.isdisjoint(span):
            raise ValueError(f"invalid CPU range in {cpuset}")
        cores.update(span)
    if len(cores) != size:
        raise ValueError(f"{cpuset} must contain {size} logical CPUs")
    return cores


def validate_slots(profile, cpusets):
    if not isinstance(cpusets, list) or not cpusets:
        raise ValueError("expected a nonempty list of CPU slots")
    used = set()
    for cpuset in cpusets:
        cores = _cores(cpuset, math.ceil(profile["cpus"]))
        if not cores.isdisjoint(used):
            raise ValueError(f"overlapping CPU slot {cpuset}")
        used.update(cores)
    gpus = profile["gpus"]
    if len(set(gpus)) != len(gpus) or any(str(int(g)) != g for g in gpus):
        raise ValueError("expected unique canonical GPU indices")


def gpu_status():
    """Record occupancy, without persisting GPU UUIDs, PIDs or process names."""
    def query(fields):
        proc = subprocess.run(["nvidia-smi", fields, "--format=csv,noheader,nounits"],
                              capture_output=True, text=True, check=True)
        return csv.reader(proc.stdout.splitlines(), skipinitialspace=True)

    devices = {}
    try:
        for index, uuid, name, utilization in query("--query-gpu=index,uuid,name,utilization.gpu"):
            devices[uuid] = dict(index=index, name=name, utilization_percent=int(utilization),
                                 compute_processes=0, busy=int(utilization) > 0)
        for uuid, in query("--query-compute-apps=gpu_uuid"):
            devices[uuid]["compute_processes"] += 1
            devices[uuid]["busy"] = True
    except (OSError, subprocess.CalledProcessError, ValueError, KeyError, csv.Error):
        return {"available": False, "gpus": {}}
    return {"available": bool(devices), "gpus": {d["index"]: d for d in devices.values()}}


@contextmanager
def reserve(profile, cpuset):
    """Hold all locks until container cleanup. Keep lock inodes between batches."""
    validate_slots(profile, [cpuset])
    keys = [f"cpu-{c}" for c in sorted(_cores(cpuset, math.ceil(profile["cpus"])))]
    keys.extend(f"gpu-{g}" for g in profile["gpus"])
    LOCK_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    with ExitStack() as stack:
        for key in keys:
            fd = os.open(LOCK_ROOT / f"{key}.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            stack.callback(os.close, fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise RuntimeError(f"{key} is reserved") from error
        if profile["gpus"]:
            inventory = gpu_status()["gpus"]
            for index in profile["gpus"]:
                if index not in inventory or inventory[index]["busy"]:
                    raise RuntimeError(f"GPU {index} busy or unavailable")
        yield


PROBE = """\
import json
from pathlib import Path

cgroup = Path('/sys/fs/cgroup')
values = {name: (cgroup / name).read_text().strip() for name in
          ('cpu.max', 'cpuset.cpus.effective', 'memory.max', 'memory.swap.max', 'pids.max')}
for name in ('memory.events', 'pids.events'):
    rows = (cgroup / name).read_text().splitlines()
    values[name] = {key: int(value) for key, value in (row.split() for row in rows)}
print(json.dumps(values))
"""


def validate_cgroup(values, profile, cpuset):
    quota, period = map(int, values["cpu.max"].split())
    if period <= 0 or Fraction(quota, period) != Fraction(str(profile["cpus"])):
        raise ValueError(f"unexpected cpu.max {values['cpu.max']}")
    size = math.ceil(profile["cpus"])
    if _cores(values["cpuset.cpus.effective"], size) != _cores(cpuset, size):
        raise ValueError(f"unexpected cpuset.cpus.effective {values['cpuset.cpus.effective']}")
    expected = {"memory.max": str(profile["memory_mib"] * 1024**2),
                "memory.swap.max": "0", "pids.max": str(profile["pids"])}
    for key, limit in expected.items():
        if values[key] != limit:
            raise ValueError(f"{key} expected {limit}, got {values[key]}")
    for key in ("oom", "oom_kill", "max"):
        if values["memory.events"][key]:
            raise ValueError(f"memory.events {key} reached {values['memory.events'][key]}")
    if values["pids.events"]["max"]:
        raise ValueError(f"pids.events max reached {values['pids.events']['max']}")


def measure(docker, name, deadline, profile, cpuset):
    result = run.checked([*docker, "exec", name, "python3", "-I", "-B", "-S", "-c", PROBE],
                         run.remaining(deadline))
    values = json.loads(result.stdout)
    validate_cgroup(values, profile, cpuset)
    return values

"""Per-host reservations and cgroup v2 measurements for the solver container."""

from contextlib import contextmanager, ExitStack
import csv
import fcntl
from fractions import Fraction
import json
import math
import os
from pathlib import Path
import re
import socket
import subprocess
import time

from bench import resources, run


CPU_ROOT = Path("/sys/devices/system/cpu")
LOCK_ROOT = Path("/var/tmp/aig-lab/.locks")


def _cores(cpuset, size=None):
    if not isinstance(cpuset, str) or not resources.CPUSET.fullmatch(cpuset):
        raise ValueError(f"invalid cpuset {cpuset!r}")
    cores = set()
    for part in cpuset.split(","):
        start, _, end = part.partition("-")
        span = range(int(start), int(end or start) + 1)
        if not span or (size is not None and len(span) > size) or not cores.isdisjoint(span):
            raise ValueError(f"invalid CPU range in {cpuset}")
        cores.update(span)
    if size is not None and len(cores) != size:
        raise ValueError(f"{cpuset} must contain {size} logical CPUs")
    return cores


def cores(cpuset):
    return _cores(cpuset)


def online():
    return _cores((CPU_ROOT / "online").read_text().strip())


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


def _assigned_slots(profile, cpu_layout):
    fields = {"host_sha256", "p_cpus", "p_siblings", "e_cpus", "reserve_cpus"}
    if (not isinstance(cpu_layout, dict) or cpu_layout.keys() != fields or profile["gpus"]
            or not isinstance(cpu_layout["host_sha256"], str)
            or not re.fullmatch("[0-9a-f]{64}", cpu_layout["host_sha256"])
            or not isinstance(cpu_layout["e_cpus"], list) or not cpu_layout["e_cpus"]):
        raise ValueError("invalid CPU-only layout")
    assigned = [cpu_layout["p_cpus"], *cpu_layout["e_cpus"]]
    validate_slots(profile, [*assigned, cpu_layout["p_siblings"], cpu_layout["reserve_cpus"]])
    return assigned


def validate_cpu_layout(profile, cpusets, cpu_layout):
    """Validate the complete CPU-only layout without consulting the local machine."""
    assigned = _assigned_slots(profile, cpu_layout)
    validate_slots(profile, cpusets)
    if set(cpusets) != set(assigned):
        raise ValueError("CPU slots differ from the configured layout")


def _check_l2(cpu, cores):
    root = CPU_ROOT / f"cpu{cpu}"
    if not any((cache / "level").read_text().strip() == "2" and
               _cores((cache / "shared_cpu_list").read_text().strip()) == cores
               for cache in (root / "cache").glob("index*")):
        raise ValueError(f"CPU {cpu} must share L2 with exactly {sorted(cores)}")


def _siblings(cpu):
    return _cores((CPU_ROOT / f"cpu{cpu}/topology/thread_siblings_list").read_text().strip())


def _check_cpu_layout(profile, cpusets, layout, online):
    assigned = _assigned_slots(profile, layout)
    if run.digest(socket.gethostname().split(".")[0].encode()) != layout["host_sha256"]:
        raise ValueError("CPU-only layout belongs to another host")
    if set(cpusets) != set(assigned) and not (len(cpusets) == 1 and cpusets[0] in assigned):
        raise ValueError("CPU slot outside configured layout")
    p_cores = _cores(layout["p_cpus"])
    siblings = _cores(layout["p_siblings"])
    reserved = _cores(layout["reserve_cpus"])
    if set().union(*map(_cores, assigned), siblings, reserved) != online:
        raise ValueError("CPU layout must partition the online CPUs")
    for cpu in sorted(p_cores | siblings | reserved):
        pair = _siblings(cpu)
        if len(pair) != 2 or cpu not in pair:
            raise ValueError(f"CPU {cpu} must belong to a distinct SMT pair")
        if not (pair <= reserved or (pair & p_cores and pair & siblings)):
            raise ValueError(f"CPU {cpu} crosses a reserved group or shares an assigned P-core")
        peer, = pair - {cpu}
        if _siblings(peer) != pair:
            raise ValueError(f"CPU {cpu} has inconsistent SMT siblings")
        _check_l2(cpu, pair)


def check_topology(profile, cpusets, cpu_layout=None):
    """Check the full mixed layout even when a worker selects a single slot."""
    validate_slots(profile, cpusets)
    online = _cores((CPU_ROOT / "online").read_text().strip())
    if cpu_layout is not None:
        _check_cpu_layout(profile, cpusets, cpu_layout, online)
        cpusets = cpu_layout["e_cpus"]
    for cpuset in cpusets:
        cores = _cores(cpuset, math.ceil(profile["cpus"]))
        if not cores <= online:
            raise ValueError(f"offline CPU in {cpuset}")
        for cpu in sorted(cores):
            if _siblings(cpu) != {cpu}:
                raise ValueError(f"CPU {cpu} has SMT siblings")
            _check_l2(cpu, cores)


def check_whole_cores(cpuset):
    """A slot or pool must own every SMT thread of its cores."""
    owned = _cores(cpuset)
    for cpu in sorted(owned):
        if not _siblings(cpu) <= owned:
            raise ValueError(f"{cpuset} holds only part of the core of CPU {cpu}")


def gpu_status(*, timeout=None):
    """Collect the private NVIDIA snapshots without changing device allocation."""
    queries = []

    def query(fields):
        args = ["nvidia-smi", fields, "--format=csv,noheader,nounits"]
        started = time.monotonic()
        try:
            proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            queries.append(dict(args=args, stdout="", stderr="", returncode=None, seconds=time.monotonic() - started))
            raise
        queries.append(dict(args=args, stdout=proc.stdout, stderr=proc.stderr, returncode=proc.returncode,
                            seconds=time.monotonic() - started))
        proc.check_returncode()
        return csv.reader(proc.stdout.splitlines(), skipinitialspace=True, strict=True)

    devices = {}
    by_uuid = {}
    try:
        for index, uuid, name, used, utilization in query(
                "--query-gpu=index,uuid,name,memory.used,utilization.gpu"):
            if (not index.isdecimal() or not uuid or not name or int(used) < 0
                    or not 0 <= int(utilization) <= 100 or index in devices or uuid in by_uuid):
                raise ValueError("invalid or duplicate GPU")
            devices[index] = dict(index=index, uuid=uuid, name=name, memory_used_mib=int(used),
                                  utilization_percent=int(utilization), compute_processes=0, processes=[])
            by_uuid[uuid] = devices[index]
        if not devices:
            raise ValueError("no GPU detected")
        for uuid, pid, used in query("--query-compute-apps=gpu_uuid,pid,used_memory"):
            if uuid not in by_uuid:
                continue
            if int(pid) <= 0 or int(used) < 0:
                raise ValueError("invalid GPU process")
            device = by_uuid[uuid]
            device["processes"].append(dict(pid=int(pid), memory_used_mib=int(used)))
            device["compute_processes"] += 1
    except (OSError, subprocess.SubprocessError, ValueError, csv.Error) as error:
        failure = RuntimeError(f"nvidia-smi query failed: {error}")
        failure.queries = queries
        raise failure from error
    return {"gpus": devices, "queries": queries}


@contextmanager
def batch_lock(root, kind, *, shared=False):
    """The dispatcher holds "dispatch" exclusively; each run worker holds "workers" shared.

    The lock is keyed by the batch id (root.name), not by the full path.
    """
    LOCK_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(LOCK_ROOT / f"batch-{root.name}.{kind}.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError(f"batch {kind} still running") from error
        yield
    finally:
        os.close(fd)


@contextmanager
def reserve(profile, cpuset, cpu_layout=None):
    """Keep one host lock per logical CPU until container cleanup."""
    validate_slots(profile, [cpuset])
    cores = _cores(cpuset, math.ceil(profile["cpus"]))
    if cpu_layout is not None:
        check_topology(profile, [cpuset], cpu_layout)
        if cpuset == cpu_layout["p_cpus"]:
            cores.update(_cores(cpu_layout["p_siblings"]))
    with lock_cpus(cores):
        yield


def _open_lock(name):
    LOCK_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    return os.open(LOCK_ROOT / name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)


@contextmanager
def _registry():
    """Only one process at a time may take CPU locks, so a pool can turn its exclusive locks into shared ones."""
    fd = _open_lock("registry.lock")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


@contextmanager
def lock_cpus(cores):
    """Hold one host lock per logical CPU."""
    with ExitStack() as stack:
        with _registry():
            for cpu in sorted(cores):
                key = f"cpu-{cpu}"
                fd = _open_lock(f"{key}.lock")
                stack.callback(os.close, fd)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as error:
                    raise RuntimeError(f"{key} is reserved") from error
        yield


@contextmanager
def share_cpus(cores, owner, admit):
    """Hold the same locks together with other batches of one owner.

    The first batch writes the owner into the lock files and must pass admit() before others can join.
    Dedicated slots and other owners are refused."""
    with ExitStack() as stack:
        with _registry():
            first = True
            for cpu in sorted(cores):
                fd = _open_lock(f"cpu-{cpu}.lock")
                stack.callback(os.close, fd)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    os.ftruncate(fd, 0)
                    os.pwrite(fd, owner.encode(), 0)
                except BlockingIOError:
                    first = False
                try:
                    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError as error:
                    raise RuntimeError(f"cpu-{cpu} is reserved") from error
                if os.pread(fd, 4096, 0).decode() != owner:
                    raise RuntimeError(f"cpu-{cpu} belongs to another pool")
            if first:
                try:
                    admit()
                except BaseException:
                    stack.close()  # Before the registry opens, so nobody joins a refused pool.
                    raise
        yield


def take_place(owner, count, stop):
    """Wait for one of `count` places shared by every batch of an owner. Closing the result frees it.

    Returns None once the event `stop` is set."""
    fds, taken = [], None
    try:
        for i in range(count):
            fds.append(_open_lock(f"place-{owner}-{i}.lock"))
        while not stop.is_set():
            for fd in fds:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    taken = fd
                    return fd
                except BlockingIOError:
                    pass
            stop.wait(0.1)
        return None
    finally:
        for fd in fds:
            if fd != taken:
                os.close(fd)


MEMORY_EVENTS = ("oom", "oom_kill", "max")

PROBE = """\
import json
import os
from pathlib import Path

cgroup = Path('/sys/fs/cgroup')
values = {name: (cgroup / name).read_text().strip() for name in
          ('cpu.max', 'cpuset.cpus.effective', 'memory.max', 'memory.swap.max', 'pids.max')}
values['affinity'] = sorted(os.sched_getaffinity(0))
values['usage_usec'] = int(dict(row.split() for row in (cgroup / 'cpu.stat').read_text().splitlines())['usage_usec'])
values['pids.peak'] = int((cgroup / 'pids.peak').read_text())
for name in ('memory.events', 'pids.events'):
    rows = (cgroup / name).read_text().splitlines()
    values[name] = {key: int(value) for key, value in (row.split() for row in rows)}
print(json.dumps(values))
"""


def validate_cgroup(values, profile, cpuset, *, shared=False):
    """A shared cpuset may hold more CPUs than the profile's quota."""
    quota, period = map(int, values["cpu.max"].split())
    if period <= 0 or Fraction(quota, period) != Fraction(str(profile["cpus"])):
        raise ValueError(f"unexpected cpu.max {values['cpu.max']}")
    size = None if shared else math.ceil(profile["cpus"])
    if _cores(values["cpuset.cpus.effective"], size) != _cores(cpuset, size):
        raise ValueError(f"unexpected cpuset.cpus.effective {values['cpuset.cpus.effective']}")
    affinity = values.get("affinity")
    if (not isinstance(affinity, list) or any(type(cpu) is not int for cpu in affinity)
            or sorted(affinity) != sorted(_cores(cpuset, size))):
        raise ValueError(f"unexpected affinity {affinity}")
    if type(values.get("usage_usec")) is not int or values["usage_usec"] < 0:
        raise ValueError("invalid cpu.stat usage_usec")
    expected = {"memory.max": str(profile["memory_mib"] * 1024**2),
                "memory.swap.max": "0", "pids.max": str(profile["pids"])}
    for key, limit in expected.items():
        if values[key] != limit:
            raise ValueError(f"{key} expected {limit}, got {values[key]}")
    events = values["memory.events"]
    if any(type(events.get(key)) is not int or events[key] < 0 for key in MEMORY_EVENTS):
        raise ValueError(f"invalid memory.events {events}")
    if type(values.get("pids.peak")) is not int or values["pids.peak"] < 0:
        raise ValueError("invalid pids.peak")
    if values["pids.events"]["max"]:
        raise ValueError(f"pids.events max reached {values['pids.events']['max']}")


def memory_events(start, end):
    """Container memory events during the run. They are model results, not infrastructure errors."""
    counts = {key: end["memory.events"][key] - start["memory.events"][key] for key in MEMORY_EVENTS}
    if any(value < 0 for value in counts.values()):
        raise ValueError(f"memory.events decreased: {counts}")
    return counts


def measure(docker, name, deadline, profile, cpuset):
    result = run.checked([*docker, "exec", name, "python3", "-I", "-B", "-S", "-c", PROBE],
                         run.remaining(deadline))
    values = json.loads(result.stdout)
    validate_cgroup(values, profile, cpuset)
    return values

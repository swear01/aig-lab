"""Container command and cgroup readings for hosts with Docker or Podman, cgroup v1 or v2.

The host names the cgroup version in GUEST_ENV; nothing is detected or guessed. Version 1 values
are returned under their version 2 names, so slots.validate_cgroup checks both. A missing
controller or file raises. On version 1 the runtime mounts the container's own groups at CGROUP,
even in the host cgroup namespace; the limit checks would reject the host's root groups.
"""

import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
from threading import Lock
import time

from harness import baseline_guest, slots

CGROUP = Path("/sys/fs/cgroup")
GUEST_ENV = "AIG_CGROUP"
VERSIONS = ("v1", "v2")


def command(text):
    """Split a client command such as `podman --root DIR`."""
    words = shlex.split(text)
    if not words:
        raise ValueError("expected a container command")
    return words


def image_id(container, image):
    """Podman prints the ID without the algorithm. Docker with the containerd store reports the
    manifest digest, Podman the config digest, so the same image can have two IDs."""
    value = subprocess.check_output([*container, "image", "inspect", "--format", "{{.Id}}", image], text=True).strip()
    return value if value.startswith("sha256:") else f"sha256:{value}"


class StartGate:
    """Keep container starts at least `gap` seconds apart, for hosts with slow disks."""

    def __init__(self, gap):
        self.gap, self.lock, self.next = gap, Lock(), 0.0

    def wait(self):
        with self.lock:
            time.sleep(max(0.0, self.next - time.monotonic()))
            self.next = time.monotonic() + self.gap


def _version():
    version = os.environ[GUEST_ENV]
    if version not in VERSIONS:
        raise ValueError(f"unknown cgroup version {version!r}")
    return version


def _text(controller, name):
    return (CGROUP / controller / name).read_text().strip()


def _pairs(controller, name):
    return {key: int(value) for key, value in (row.split() for row in _text(controller, name).splitlines())}


def cpu():
    """CPU seconds of the whole container, including running jobs."""
    if _version() == "v2":
        return baseline_guest.cpu()
    return int(_text("cpuacct", "cpuacct.usage")) / 1e9


def read():
    """The container's limits and counters at this moment."""
    if _version() == "v2":
        return json.loads(subprocess.check_output([sys.executable, "-I", "-B", "-S", "-c", slots.PROBE]))
    memory = int(_text("memory", "memory.limit_in_bytes"))
    oom = _pairs("memory", "memory.oom_control")
    if oom["oom_kill_disable"]:
        raise RuntimeError(f"unexpected memory.oom_control {oom}")
    limit = _text("pids", "pids.max")
    # With no swap allowed both limits are equal, and the kernel counts a hit on whichever it checks first.
    hits = sum(int(_text("memory", name)) for name in ("memory.failcnt", "memory.memsw.failcnt"))
    # Version 1 counts kills but not failed allocations, so oom repeats oom_kill.
    return {
        "cpu.max": f"{_text('cpu', 'cpu.cfs_quota_us')} {_text('cpu', 'cpu.cfs_period_us')}",
        "cpuset.cpus.effective": _text("cpuset", "cpuset.effective_cpus"),
        "affinity": sorted(os.sched_getaffinity(0)),
        "usage_usec": int(_text("cpuacct", "cpuacct.usage")) // 1000,
        "process_seconds": sum(os.times()[:4]),
        "memory.max": str(memory),
        "memory.swap.max": str(int(_text("memory", "memory.memsw.limit_in_bytes")) - memory),
        "memory.peak": int(_text("memory", "memory.max_usage_in_bytes")),
        "memory.events": {"oom": oom["oom_kill"], "oom_kill": oom["oom_kill"],
                          "max": hits},
        "pids.max": limit,
        "pids.peak": int(_text("pids", "pids.peak")),
        "pids.events": _pairs("pids", "pids.events"),
    }


def validate(values, version, profile, cpuset, *, shared=False):
    slots.validate_cgroup(values, profile, cpuset, shared=shared)
    if version == "v1":
        peak = values["memory.peak"]
        if type(peak) is not int or peak <= 0:  # Forced charges can pass the limit slightly.
            raise ValueError(f"invalid memory.peak {peak}")
        # cpuacct also covers container start-up, so it cannot be below what the search itself used.
        used, own = values["usage_usec"] / 1e6, values["process_seconds"]
        if used < own * 0.99 - 0.1:
            raise ValueError(f"cgroup CPU {used} s is below process CPU {own} s")

"""Admission for the mixed CPU-only machine. No host configuration changes."""

from datetime import datetime, time, timedelta
import fcntl
import math
import os
from pathlib import Path
from zoneinfo import ZoneInfo

from bench import run
from harness import slots


def validate(cfg, profile):
    guard = cfg.get("host_guard")
    keys = {"pool_mib", "system_mib", "minimum_free_mib", "timezone", "quiet_start", "quiet_end"}
    if isinstance(guard, dict) and "overcommit" in guard:
        keys.add("overcommit")
    if not isinstance(guard, dict) or guard.keys() != keys:
        raise ValueError("invalid CPU host guard")
    for k in ("pool_mib", "system_mib", "minimum_free_mib"):
        if type(guard[k]) is not int or guard[k] <= 0:
            raise ValueError(f"invalid CPU guard {k}")
    if (not all(isinstance(guard[k], str) for k in ("timezone", "quiet_start", "quiet_end"))
            or time.fromisoformat(guard["quiet_start"]) >= time.fromisoformat(guard["quiet_end"])):
        raise ValueError("invalid backup window")
    ZoneInfo(guard["timezone"])
    machine, = cfg["machines"]
    slots.validate_cpu_layout(profile, machine["cpusets"], cfg.get("cpu_layout"))
    share = guard["pool_mib"] // len(machine["cpusets"])
    if "overcommit" in guard:
        policy = guard["overcommit"]
        if (not isinstance(policy, dict) or policy.keys() != {"admit_mib", "shed_mib", "sample_seconds", "max_retries"}
                or any(type(policy[k]) is not int or policy[k] <= 0 for k in ("admit_mib", "shed_mib", "max_retries"))
                or type(policy["sample_seconds"]) not in (int, float)
                or not math.isfinite(policy["sample_seconds"]) or not 0 < policy["sample_seconds"] <= cfg["sample_seconds"]
                or not guard["minimum_free_mib"] < policy["shed_mib"] < policy["admit_mib"] <= guard["system_mib"]
                or not share < profile["memory_mib"] <= guard["pool_mib"]):
            raise ValueError("invalid CPU memory overcommit policy")
    elif (profile["memory_mib"] != share
            or guard["minimum_free_mib"] > guard["system_mib"]):
        raise ValueError("invalid CPU host memory split")


def quiet(batch, now=None):
    """Drain slots before the scheduled backup. Never stop a running service."""
    guard = batch["host_guard"]
    zone = ZoneInfo(guard["timezone"])
    now = datetime.now(zone) if now is None else now.astimezone(zone)
    end = now + timedelta(seconds=sum(batch[k] for k in ("duration", "preflight_seconds", "archive_seconds")))
    start, finish = (time.fromisoformat(guard[k]) for k in ("quiet_start", "quiet_end"))
    for day in (now.date(), end.date()):
        if now < datetime.combine(day, finish, zone) and end >= datetime.combine(day, start, zone):
            return True
    return False


def memory(guard, reserve_mib):
    values = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, _, value = line.partition(":")
        if key in ("MemTotal", "MemAvailable") and value.endswith(" kB"):
            values[key] = int(value.split()[0]) // 1024
    if (values["MemTotal"] < guard["pool_mib"] + guard["system_mib"]
            or values["MemAvailable"] < reserve_mib + guard["minimum_free_mib"]):
        raise RuntimeError("insufficient memory on CPU host")
    return values["MemAvailable"]


class MemoryPressure(ValueError):
    """Only this infrastructure failure is eligible for a bounded, single-run retry."""


def admit(guard):
    return memory(guard, 0) >= guard["overcommit"]["admit_mib"]


def pressure_probe(stack, batch, docker, name, deadline):
    """One worker over its fair share sheds load. Hold the lock through docker rm."""
    guard = batch["host_guard"]
    policy = guard["overcommit"]
    pid = run.container_state(docker, name, deadline)["Pid"]
    try:
        if type(pid) is not int or pid <= 0:
            raise ProcessLookupError("container exited before memory monitoring")
        group = Path(f"/proc/{pid}/cgroup").read_text().strip().removeprefix("0::")
    except (FileNotFoundError, ProcessLookupError) as error:
        free = memory(guard, 0)
        if free < policy["shed_mib"]:
            raise MemoryPressure(f"container disappeared with {free} MiB available") from error
        raise
    if not group.startswith("/") or group == "/" or ".." in Path(group).parts:
        raise ValueError("missing container cgroup")
    current = Path("/sys/fs/cgroup") / group.lstrip("/") / "memory.current"
    share = guard["pool_mib"] * 1024**2 // len(batch["cpusets"])
    fd = os.open(slots.LOCK_ROOT / "memory-pressure.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    stack.callback(os.close, fd)

    def probe(report):
        free = memory(guard, 0)
        report["host_min_available_mib"] = min(report["host_min_available_mib"], free)
        if free >= policy["shed_mib"]:
            return
        try:
            used = int(current.read_text())
        except FileNotFoundError as error:
            raise MemoryPressure(f"container cgroup disappeared with {free} MiB available") from error
        if used <= share:
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        # Another worker may have finished teardown since the sample.
        free = memory(guard, 0)
        if free >= policy["shed_mib"]:
            fcntl.flock(fd, fcntl.LOCK_UN)
            return
        report["host_min_available_mib"] = min(report["host_min_available_mib"], free)
        report["pressure_bytes"] = used
        raise MemoryPressure(f"CPU host contention: {free} MiB available, container using {used} bytes")

    return probe


def check_run(report, guard):
    if report["host_min_available_mib"] < guard["minimum_free_mib"]:
        raise ValueError("CPU host below memory safety floor")
    events = report["memory_events"]
    # An external OOM can kill a process without the container reaching its own cap.
    if "overcommit" in guard and events["oom_kill"] and (
            not events["max"] or events["oom_kill"] > events["oom"]
            or report["host_min_available_mib"] < guard["overcommit"]["shed_mib"]):
        raise MemoryPressure("OOM kill with host pressure or insufficient local limit evidence")
    if events["oom_kill"] and not (events["oom"] and events["max"]):
        raise ValueError("OOM kill without a local memory-limit event")

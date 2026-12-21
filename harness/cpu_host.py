"""Admission for the mixed CPU-only machine. No host configuration changes."""

from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from harness import slots


def validate(cfg, profile):
    guard = cfg.get("host_guard")
    keys = {"pool_mib", "system_mib", "minimum_free_mib", "timezone", "quiet_start", "quiet_end"}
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
    if (profile["memory_mib"] != guard["pool_mib"] // len(machine["cpusets"])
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


def check_run(report, guard):
    if report["host_min_available_mib"] < guard["minimum_free_mib"]:
        raise ValueError("CPU host below memory safety floor")
    events = report["memory_events"]
    # An external OOM can kill a process without the container reaching its own cap.
    if events["oom_kill"] and not (events["oom"] and events["max"]):
        raise ValueError("OOM kill without a local memory-limit event")

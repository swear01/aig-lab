"""Admission for the host's single shared Flash compute pool."""

from pathlib import Path

from harness import slots


def validate(cfg, flash_models):
    if cfg["models"].keys() != flash_models.keys() or any(
            spec[key] != flash_models[alias][key]
            for alias, spec in cfg["models"].items() for key in ("adapter", "provider", "model")):
        raise ValueError("shared compute requires the Flash track")
    policy = cfg["scheduling"]
    fields = {"mode", "agents_per_slot", "idle_cpuset", "idle_cpus", "host_reserve_mib", "update_seconds"}
    if not isinstance(policy, dict) or policy.keys() != fields or policy["mode"] != "shared_compute":
        raise ValueError("invalid scheduling policy")
    for key in ("agents_per_slot", "host_reserve_mib", "update_seconds"):
        if type(policy[key]) is not int or policy[key] <= 0:
            raise ValueError(f"invalid scheduling {key}")
    if type(policy["idle_cpus"]) is not float or not 0 < policy["idle_cpus"] < 1:
        raise ValueError("idle_cpus must be a fraction of one CPU")
    idle = slots._cores(policy["idle_cpuset"], 1)
    for machine in cfg["machines"]:
        if not any(idle <= slots._cores(cpuset) for cpuset in machine["cpusets"]):
            raise ValueError("idle_cpuset must be inside the compute pool")


def available_mib():
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            fields = line.split()
            if len(fields) == 3 and fields[1].isdecimal() and fields[2] == "kB":
                return int(fields[1]) // 1024
            break
    raise RuntimeError("cannot read MemAvailable from /proc/meminfo")


def check_memory(policy, profile):
    available = available_mib()
    if available < policy["host_reserve_mib"] + profile["memory_mib"]:
        raise RuntimeError(f"insufficient host memory for another Flash container ({available} MiB available)")
    return available


def admission(batch, profile):
    """Charge the entire memory limit per agent before launching any containers."""
    policy = batch["scheduling"]
    available = check_memory(policy, profile)
    requested = policy["agents_per_slot"] * len(batch["cpusets"])
    reserve, limit = policy["host_reserve_mib"], profile["memory_mib"]
    return dict(agents=min(requested, (available - reserve) // limit), requested_agents=requested,
                available_mib=available, host_reserve_mib=reserve, memory_mib=limit)

"""Container resource profiles. Values live in configs/resources/*.json, never in code."""

import json
from pathlib import Path
import re

KEYS = {"purpose", "cpus", "memory_mib", "pids", "shm_mib", "tmpfs_mib", "gpus"}
MOUNTS = ("task", "work", "tmp")
CPUSET = re.compile(r"^\d+(-\d+)?(,\d+(-\d+)?)*$")


def _positive(value, name, kind=int):
    if type(value) is not kind and not (kind is float and type(value) is int):
        raise ValueError(f"resource profile {name} must be a {kind.__name__}")
    if value <= 0:
        raise ValueError(f"resource profile {name} must be positive")
    return value


def validate(profile):
    if not isinstance(profile, dict) or profile.keys() != KEYS:
        raise ValueError(f"resource profile requires exactly {sorted(KEYS)}")
    if not isinstance(profile["purpose"], str) or not profile["purpose"].strip():
        raise ValueError("resource profile purpose must be a non-empty string")
    _positive(profile["cpus"], "cpus", float)
    for name in ("memory_mib", "pids", "shm_mib"):
        _positive(profile[name], name)
    tmpfs = profile["tmpfs_mib"]
    if not isinstance(tmpfs, dict) or tmpfs.keys() != set(MOUNTS):
        raise ValueError(f"resource profile tmpfs_mib requires exactly {list(MOUNTS)}")
    for mount in MOUNTS:
        _positive(tmpfs[mount], f"tmpfs_mib.{mount}")
    # tmpfs pages are charged to the container memory limit.
    if sum(tmpfs.values()) + profile["shm_mib"] >= profile["memory_mib"]:
        raise ValueError("tmpfs and shm must leave memory for processes")
    gpus = profile["gpus"]
    if not isinstance(gpus, list) or any(not isinstance(g, str) or not g.isdigit() for g in gpus):
        raise ValueError("resource profile gpus must be a list of device index strings")
    return profile


def load(path):
    data = Path(path).read_bytes()
    try:
        profile = json.loads(data)
    except json.JSONDecodeError as error:
        raise ValueError(f"resource profile is not valid JSON: {error}") from error
    return validate(profile), data


def docker_args(profile, cpuset=None):
    """Docker create flags for a validated profile. cpuset pins the run to host cores."""
    memory = f"{profile['memory_mib']}m"
    args = ["--cpus", str(profile["cpus"]), "--memory", memory, "--memory-swap", memory,
            # Keep the scope's swap limit aligned with the cgroup across systemd reloads.
            "--annotation", "org.systemd.property.MemorySwapMax=uint64 0",
            "--pids-limit", str(profile["pids"]), "--shm-size", f"{profile['shm_mib']}m"]
    if cpuset is not None:
        if not CPUSET.match(cpuset):
            raise ValueError("cpuset must look like 0-3 or 0,2,4")
        args += ["--cpuset-cpus", cpuset]
    tmpfs = profile["tmpfs_mib"]
    args += ["--tmpfs", f"/task:rw,nosuid,nodev,size={tmpfs['task']}m,mode=1777",
             "--tmpfs", f"/work:rw,exec,nosuid,nodev,size={tmpfs['work']}m,mode=1777",
             "--tmpfs", f"/tmp:rw,nosuid,nodev,size={tmpfs['tmp']}m,mode=1777"]
    if profile["gpus"]:
        # Docker parses --gpus as CSV, so a multi-device list needs inner quotes.
        args += ["--gpus", '"device=' + ",".join(profile["gpus"]) + '"']
    return args

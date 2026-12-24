"""Strict configuration. Every resource limit comes from the file; nothing has a default."""

import json
import re

FIELDS = {
    "container": {"slice": (str, type(None)), "user": str, "pids": int, "cpuset": str, "shm_mib": int, "results_mib": int, "tmpfs_mib": dict},
    "lanes": {"light_slots": int, "light_cpus": float, "light_mem_mib": int, "light_cpu_seconds": float,
              "light_mem_fraction": float, "light_weight": int, "heavy_slots": int, "heavy_slots_max": int,
              "heavy_cpu_busy": float, "heavy_cpus": float,
              "heavy_cpus_max": float, "heavy_mem_mib": int, "heavy_weight": int, "heavy_turn_seconds": float,
              "starve_seconds": float},
    "memory": {"budget_mib": int, "task_reserve_mib": int, "stop_available_mib": int, "kill_available_mib": int,
               "stop_psi_some_avg10": (float, type(None)), "stall_seconds": float},
    "service": {"tasks": int, "output_bytes": int, "tick_seconds": float, "wait_seconds": float,
                "min_free_disk_mib": int, "backend_errors": int},
}


def check(cfg):
    if not isinstance(cfg, dict) or cfg.keys() != FIELDS.keys() | {"purpose", "images"}:
        raise ValueError("configuration sections differ from the schema")
    for section, fields in FIELDS.items():
        if not isinstance(cfg[section], dict) or cfg[section].keys() != fields.keys():
            raise ValueError(f"{section}: fields differ from the schema")
        for name, kind in fields.items():
            value = cfg[section][name]
            kinds = kind if isinstance(kind, tuple) else (kind,)
            allowed = kinds + ((int,) if float in kinds else ())
            if isinstance(value, bool) or not isinstance(value, allowed):
                raise ValueError(f"{section}.{name}: wrong type")
            if isinstance(value, (int, float)) and not 0 < value < float("inf"):
                raise ValueError(f"{section}.{name}: must be positive and finite")
    images, box, lanes, memory = cfg["images"], cfg["container"], cfg["lanes"], cfg["memory"]
    if not isinstance(images, dict) or not images or any(not isinstance(v, str) or not v for v in images.values()):
        raise ValueError("images must map names to image references")
    if box["slice"] is not None and not re.fullmatch(r"[a-z]+\.slice", box["slice"]):
        raise ValueError("container.slice must be a top-level systemd slice")
    if not re.fullmatch(r"[1-9]\d*:[1-9]\d*", box["user"]):
        raise ValueError("container.user must be a numeric non-root uid:gid")
    if not re.fullmatch(r"\d+(-\d+)?(,\d+(-\d+)?)*", box["cpuset"]) or any(
            int(part.split("-")[0]) > int(part.split("-")[-1]) for part in box["cpuset"].split(",")):
        raise ValueError("container.cpuset must be a CPU list")
    if any(not re.fullmatch(r"/[a-z]+", path) or path == "/agentq" or type(size) is not int or size < 1
           for path, size in box["tmpfs_mib"].items()):
        raise ValueError("container.tmpfs_mib must map top-level directories other than /agentq to sizes")
    if lanes["light_mem_fraction"] > 1 or lanes["heavy_cpus"] > lanes["heavy_cpus_max"] \
            or lanes["heavy_slots"] > lanes["heavy_slots_max"] or lanes["heavy_cpu_busy"] > 1:
        raise ValueError("lanes: inconsistent limits")
    if memory["kill_available_mib"] >= memory["stop_available_mib"]:
        raise ValueError("memory.kill_available_mib must be below stop_available_mib")
    if heavy_room(cfg) < memory["task_reserve_mib"] + lanes["heavy_mem_mib"]:
        raise ValueError("memory.budget_mib cannot hold the light lane, one task and one heavy job")
    return cfg


def heavy_room(cfg):
    """RAM left for heavy jobs and resident use once the light lane is reserved in full."""
    return cfg["memory"]["budget_mib"] - cfg["lanes"]["light_slots"] * cfg["lanes"]["light_mem_mib"]


def load(path):
    with open(path) as file:
        return check(json.load(file))

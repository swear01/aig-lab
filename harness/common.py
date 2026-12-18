"""Shared record format and validation for the development harness."""

import json
import os
import socket
from pathlib import Path
import re

from bench import resources, run
from harness import identity, slots

ROOT = Path(__file__).resolve().parents[1]


def dump(path, data):
    tmp = path.with_suffix(".writing")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    tmp.replace(path)


def read(path):
    return json.loads(path.read_bytes())


def label(batch, key, case):
    return f"{key}-{case}-{batch['models'][key]['effort']}"


def machines(cfg):
    records = []
    seen = set()
    for item in cfg["machines"]:
        key = item["host"]
        if not isinstance(key, str):
            raise ValueError("invalid host")
        host = os.path.expandvars(key)
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", host) or host in seen:
            raise ValueError("missing or repeated machine name")
        seen.add(host)
        records.append(dict(item, host=host))
    return records


def host_config(cfg, hostname=None):
    host = hostname or socket.gethostname().split(".")[0]
    nodes = machines(cfg)
    for index, item in enumerate(nodes):
        if item["host"] == host:
            return dict(cfg, machines=nodes, host=host, cpusets=item["cpusets"],
                        order=cfg["order"][index::len(nodes)], root=item["root"])
    raise ValueError("this machine is not in the batch")


def load_config(path):
    if path.resolve().parent != ROOT / "configs/batches":
        raise ValueError("expected a repository batch config")
    cfg = read(path)
    required = {"models", "order", "smoke_case", "duration", "archive_seconds", "children",
                "depth", "preflight_seconds", "stop", "token_policy", "image", "resources",
                "machines", "sample_seconds", "gpu", "tool_info", "provider_retry"}
    if not isinstance(cfg, dict):
        raise ValueError("expected a batch object")
    if cfg.keys() != required:
        raise ValueError(f"missing or unexpected config keys: {required ^ cfg.keys()}")
    for field in ("sample_seconds", "children", "duration", "archive_seconds", "preflight_seconds", "depth"):
        minimum = 0 if field in ("depth", "children") else 1
        if type(cfg[field]) is not int or cfg[field] < minimum:
            raise ValueError(f"invalid {field}")
    retry = cfg["provider_retry"]
    if (not isinstance(retry, dict) or retry.keys() != {"max_retries", "base_delay_ms"}
            or type(retry["max_retries"]) is not int or retry["max_retries"] < 0
            or type(retry["base_delay_ms"]) is not int or retry["base_delay_ms"] < 1):
        raise ValueError("invalid provider_retry")
    if cfg["stop"] != "autonomous" or cfg["token_policy"] != "native":
        raise ValueError("unsupported stop or token policy")
    if not isinstance(cfg["image"], dict):
        raise ValueError("expected a pinned image identity")
    identity.validate_definition(cfg["image"])
    if not isinstance(cfg["models"], dict) or not cfg["models"]:
        raise ValueError("expected named models")
    for key, model in cfg["models"].items():
        if not isinstance(model, dict) or model.keys() != {"adapter", "provider", "model", "effort", "allowed_responses"}:
            raise ValueError("incomplete model configuration")
        if model["adapter"] not in ("pi", "claude") or "fable" in json.dumps(model).lower():
            raise ValueError("disallowed model or adapter")
        ids = model["allowed_responses"]
        if not isinstance(ids, list) or not ids or not all(
            isinstance(item, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", item)
            for item in [model["model"], model["provider"], *ids]
        ):
            raise ValueError("invalid provider or model IDs")
        for part in (key, model["effort"]):
            if not isinstance(part, str) or not re.fullmatch(r"[a-zA-Z0-9_]+", part):
                raise ValueError("invalid run label")
    order = cfg["order"]
    if (not isinstance(order, list) or not all(isinstance(c, str) and re.fullmatch(r"\w+", c) for c in order)
            or len(set(order)) != len(order) or cfg["smoke_case"] not in order):
        raise ValueError("invalid case order or smoke case")
    name = cfg["resources"]
    if name != "configs/resources/e0-gpu.json" or cfg["gpu"] != "shared":
        raise ValueError("shared GPU runs require the E0 GPU profile")
    profile, _ = resources.load(ROOT / name)
    if not profile["gpus"] or not cfg["machines"] or not isinstance(cfg["machines"], list):
        raise ValueError("expected a GPU and machine list")
    for item in cfg["machines"]:
        if (not isinstance(item, dict) or set(item) != {"host", "cpusets", "root"}
                or item["root"] != "/var/tmp/aig-lab/<batch>/"):
            raise ValueError("invalid machine configuration")
        slots.validate_slots(profile, item["cpusets"])
    return cfg, profile


def fingerprint(config, cfg):
    paths = [config.resolve(), ROOT / cfg["resources"]]
    for folder in ("bench", "harness"):
        paths.extend(p for p in (ROOT / folder).rglob("*") if p.suffix in (".py", ".ts") and p.is_file())
    return {str(p.relative_to(ROOT)): run.digest(p.read_bytes()) for p in sorted(paths)}

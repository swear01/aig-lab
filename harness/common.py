"""Shared record format and validation for the development harness."""

import json
from pathlib import Path
import re

from bench import resources, run
from harness import slots

ROOT = Path(__file__).resolve().parents[1]


def dump(path, data):
    tmp = path.with_suffix(".writing")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    tmp.replace(path)


def read(path):
    return json.loads(path.read_bytes())


def label(batch, key, case):
    return f"{key}-{case}-{batch['models'][key]['effort']}"


def load_config(path):
    if path.resolve().parent != ROOT / "configs/batches":
        raise ValueError("expected a repository batch config")
    cfg = read(path)
    required = {"models", "order", "smoke_case", "duration", "archive_seconds", "children",
                "depth", "preflight_seconds", "stop", "token_policy", "image", "resources",
                "cpusets", "gpu", "tool_info"}
    if not isinstance(cfg, dict):
        raise ValueError("expected a batch object")
    if cfg.keys() != required:
        raise ValueError(f"missing or unexpected config keys: {required ^ cfg.keys()}")
    for field in ("children", "duration", "archive_seconds", "preflight_seconds", "depth"):
        minimum = 0 if field in ("depth", "children") else 1
        if type(cfg[field]) is not int or cfg[field] < minimum:
            raise ValueError(f"invalid {field}")
    if cfg["stop"] != "autonomous" or cfg["token_policy"] != "native":
        raise ValueError("unsupported stop or token policy")
    if not isinstance(cfg["image"], str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", cfg["image"]):
        raise ValueError("pin the local Docker image ID")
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
    if name not in ("configs/resources/e0-cpu.json", "configs/resources/e0-gpu.json"):
        raise ValueError("use an approved E0 profile")
    profile, _ = resources.load(ROOT / name)
    if cfg["gpu"] is not bool(profile["gpus"]):
        raise ValueError("GPU selection disagrees with profile")
    slots.validate_slots(profile, cfg["cpusets"])
    return cfg, profile


def fingerprint(config, cfg):
    paths = [config.resolve(), ROOT / cfg["resources"]]
    for folder in ("bench", "harness"):
        paths.extend(p for p in (ROOT / folder).rglob("*") if p.suffix in (".py", ".ts") and p.is_file())
    return {str(p.relative_to(ROOT)): run.digest(p.read_bytes()) for p in sorted(paths)}

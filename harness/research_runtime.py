"""Immutable research interface, separate from the mutable solver tree."""

import hashlib
import json
from pathlib import Path

from harness import adapters, codex
from harness.common import ROOT, delegation_text, fill, read

CONFIG = ROOT / "configs/research"
REFERENCES = [f"docs/{name}.md#astra-自主研究" for name in ("proposal", "protocol", "environment")]


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()


def neutralize(out, limits):
    # One public, read-only file hides the E-series strategy manual. Never mount the repo.
    dest = out / "resources.txt"
    with dest.open("xb") as stream:
        stream.write((CONFIG / "resources.txt").read_bytes())
    dest.chmod(0o444)
    limits.extend(["--mount", f"type=bind,src={dest},dst=/opt/eda/README.txt,readonly"])


def environment(role, seconds, children):
    env = read(CONFIG / f"{role}.json")
    profile = read(ROOT / read(CONFIG / "batch.json")["resources"])
    env["tool_info"] += (f" Shared task limits: {profile['cpus']} CPUs, {profile['memory_mib']} MiB RAM, "
                         f"{profile['pids']} processes, shared GPU.")
    if role == "outer":
        env["prompt"] = fill(env["prompt"], dict(seconds=str(seconds), tool_info=env["tool_info"],
                                                 delegation=delegation_text(env, "delegation", children)))
    return env


def check_interface(folder, agent, role, child):
    cfg = read(folder / "config.json")
    spec = agent.get("interface")
    if not isinstance(spec, dict):
        raise ValueError("missing research agent interface evidence")
    if (cfg["role"] != role or cfg["research_system"] != spec["system"] or spec["sources"]
            or spec["provider"] != cfg["model"]["provider"] or agent.get("failure")
            or spec["tools"] != codex.tools(adapters.tools_env(cfg, folder, child))):
        raise ValueError("research agent interface changed")


def check_inner(out, batch):
    from harness import research_snapshot
    from harness.common import fingerprint, load_config

    reg = batch["research"]
    cfg, _ = load_config(CONFIG / "batch.json", research_order=batch["order"])
    if "fleet" in batch:
        from harness import fleet_policy
        fleet = fleet_policy.settings()
        if (batch["fleet"] != fleet or reg["line"] != fleet["line"]
                or len(batch["cpusets"]) != 1 or batch["cpusets"][0] not in fleet["nodes"][batch["host"]]):
            raise ValueError("invalid fleet placement")
        cfg.update(cpusets=batch["cpusets"], subscription_stop_percent=fleet["quota"]["stop"])
    if reg["split"] == "diagnostic":
        from harness.diagnosis import PLAN
        plan = read(PLAN)
        if reg["line"] != plan["line"] or reg.get("plan_digest") != digest(plan):
            raise ValueError("unexpected diagnostic")
        cfg["subscription_stop_percent"] = plan["behavior"]["subscription_stop_percent"]
    if (batch["role"] != "inner" or batch["source"] != fingerprint(CONFIG / "batch.json", cfg)
            or any(cfg[k] != batch[k] for k in cfg.keys() - {"machines"})
            or reg["system"] != read(CONFIG / "plan.json")["system"]
            or reg["base"] != batch["image"]["config_digest"]
            or reg["split"] not in ("development", "heldout", "diagnostic")):
        raise ValueError("research condition changed")
    research_snapshot.verify(Path(reg["store"]), reg["snapshot"], reg["base"], reg["policy"])
    for label in read(out / "progress.json")["done"]:
        if (out / label / "resources.txt").read_bytes() != (CONFIG / "resources.txt").read_bytes():
            raise ValueError("resource entry changed")

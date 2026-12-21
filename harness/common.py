"""Shared record format and validation for the development harness."""

import json
import os
import socket
from pathlib import Path
import re

from bench import resources, run
from harness import cpu_host, flash_capacity, identity, slots

ROOT = Path(__file__).resolve().parents[1]
POLICY_FILE = ROOT / "configs/submission-policy.json"
POLICIES = json.loads(POLICY_FILE.read_bytes())
SUBMISSION_POLICY = POLICIES["current"]
TASK = "configs/task.json"
CPU_BATCH = "configs/batches/e3-cpu-mixed.json"
VERSIONS = "configs/versions"
SIZES = {"one", "two", "many"}


def dump(path, data):
    tmp = path.with_suffix(".writing")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    tmp.replace(path)


def read(path):
    return json.loads(path.read_bytes())


def submission_policy(batch):
    """GPU batches between the verifier change and explicit recording have frozen source hashes."""
    if "submission_policy" in batch:
        policy = batch["submission_policy"]
        if not isinstance(policy, str) or not policy:
            raise ValueError("invalid submission policy")
        return policy
    source = batch.get("source", {})
    for known in POLICIES["legacy"]:
        if known["source"] and known["source"].items() <= source.items():
            return known["policy"]
    return "legacy-unspecified"


def label(batch, key, case):
    return f"{key}-{case}-{batch['models'][key]['effort']}"


def assignments(batch):
    prior = batch.get("predecessor", {}).get("completed", {})
    return {label(batch, k, c): (k, c) for c in batch["order"] for k in batch["models"]
            if label(batch, k, c) not in prior}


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


def fill(template, values):
    """Replace each known {name} token once; braces elsewhere and substituted text stay untouched."""
    pattern = "|".join(map(re.escape, ["{" + k + "}" for k in values]))
    return re.sub(pattern, lambda m: values[m.group()[1:-1]], template)


def strings(value, keys):
    return isinstance(value, dict) and value.keys() == set(keys) and all(isinstance(v, str) for v in value.values())


def validate_environment(env):
    if not isinstance(env, dict) or env.keys() != {"prompt", "tool_info", "delegation", "delegate_tool",
                                                   "tools", "helper_prompt"}:
        raise ValueError("invalid environment keys")
    tools = env["tools"]
    if (not strings(env["delegation"], SIZES) or not strings(env["delegate_tool"], SIZES)
            or not isinstance(tools, dict) or tools.keys() != {"pi", "claude"}
            or not all(strings(t, ("run_python", "submit")) for t in tools.values())
            or not isinstance(env["prompt"], str) or not isinstance(env["tool_info"], str)
            or not isinstance(env["helper_prompt"], str)):
        raise ValueError("invalid environment")
    for text, names in ((env["prompt"], ("goal", "submit", "public")),
                        (env["helper_prompt"], ("number", "remaining", "tool_info", "public", "task"))):
        if any(text.count("{" + n + "}") != 1 for n in names):
            raise ValueError("environment template placeholder must appear exactly once")


def delegation_text(env, key, children):
    if key == "delegation" and not children:
        return ""
    size = "many" if children > 2 else "two" if children == 2 else "one"
    return fill(env[key][size], {"children": str(children)})


def public_text(task):
    return "\n".join(n + ":\n" + (task / n).read_text() for n in run.PUBLIC_FILES)


def task_statement(task_text, seconds, public):
    return fill(task_text["goal"], {"seconds": str(seconds)}) + "\n" + task_text["submit"] + "\n" + public


def render_prompt(env, task_text, seconds, children, public):
    return fill(env["prompt"], {
        "goal": fill(task_text["goal"], {"seconds": str(seconds)}), "submit": task_text["submit"],
        "tool_info": env["tool_info"], "delegation": delegation_text(env, "delegation", children),
        "public": public})


MODEL_KEYS = {"adapter", "provider", "model", "effort", "allowed_responses"}
# Absent in configs written before these existed; those batches ran with the clients' own defaults.
OPTIONAL_KEYS = {"cpu_layout", "host_guard", "auto_compact_tokens", "scheduling", "subscription_stop_percent"}
OPTIONAL_MODEL_KEYS = {"context_window", "billing", "api"}


def validate_billing(model):
    """billing is "subscription" or "api"; api billing names the key's environment variable and expected organization."""
    if model["adapter"] == "codex":
        if model.get("billing") != "subscription" or "api" in model:
            raise ValueError("Codex requires subscription billing without API settings")
        return
    if "billing" not in model:
        if "api" in model:
            raise ValueError("api settings without billing")
        return
    api = model.get("api")
    fields = {"key_env", "expected_org"} | ({"provider"} if model["adapter"] == "pi" else set())
    if (model["billing"] not in ("subscription", "api") or not isinstance(api, dict) or api.keys() != fields
            or not all(isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", v) for v in api.values())):
        raise ValueError("invalid billing settings")


def environment_file(cfg):
    name = "environment-cpu.json" if cfg.get("gpu") == "none" else "environment.json"
    return ROOT / VERSIONS / cfg["version"] / name


def load_config(path, *, research_order=None):
    if research_order is not None:
        if path.resolve() != ROOT / "configs/research/batch.json":
            raise ValueError("unregistered research config")
    elif path.resolve().parent != ROOT / "configs/batches":
        raise ValueError("expected a repository batch config")
    cfg = read(path)
    required = {"models", "order", "duration", "archive_seconds", "children",
                "depth", "preflight_seconds", "stop", "token_policy", "version", "task", "resources",
                "machines", "sample_seconds", "gpu_query_seconds", "gpu", "provider_retry", "python"}
    if not isinstance(cfg, dict):
        raise ValueError("expected a batch object")
    if research_order is not None:
        cfg["order"] = research_order
    cpu = cfg.get("gpu") == "none"
    if cpu:
        required.remove("gpu_query_seconds")
        required.update(("cpu_layout", "host_guard"))
    elif "host_guard" in cfg or "cpu_layout" in cfg:
        raise ValueError("CPU exceptions require the dedicated CPU profile")
    if not required <= cfg.keys() or cfg.keys() - required - OPTIONAL_KEYS:
        raise ValueError(f"missing or unexpected config keys: {required ^ (cfg.keys() - OPTIONAL_KEYS)}")
    compact = cfg.get("auto_compact_tokens")
    if "auto_compact_tokens" in cfg and (type(compact) is not int or compact < 100000):
        raise ValueError("invalid auto_compact_tokens")
    for field in ("sample_seconds", "gpu_query_seconds", "children", "duration", "archive_seconds", "preflight_seconds", "depth"):
        if cpu and field == "gpu_query_seconds":
            continue
        minimum = 0 if field in ("depth", "children") else 1
        if type(cfg[field]) is not int or cfg[field] < minimum:
            raise ValueError(f"invalid {field}")
    python = cfg["python"]
    if not isinstance(python, str) or not os.path.isabs(python):
        raise ValueError("python must be an absolute interpreter path")
    retry = cfg["provider_retry"]
    if (not isinstance(retry, dict) or retry.keys() != {"max_retries", "base_delay_ms"}
            or type(retry["max_retries"]) is not int or retry["max_retries"] < 0
            or type(retry["base_delay_ms"]) is not int or retry["base_delay_ms"] < 1):
        raise ValueError("invalid provider_retry")
    if cfg["stop"] != "autonomous" or cfg["token_policy"] != "native":
        raise ValueError("unsupported stop or token policy")
    version = cfg["version"]
    if research_order is not None:
        if (version != "astra" or cfg["task"] != "configs/research/task.json"
                or set(cfg["models"]) != {"astra"} or cfg["models"]["astra"]["adapter"] != "codex"
                or cpu or "scheduling" in cfg or len(cfg["machines"]) != 1):
            raise ValueError("invalid research settings")
        from harness.research_runtime import environment
        cfg.update(image=read(ROOT / read(path.parent / "plan.json")["base_image"]),
                   environment=environment("inner", cfg["duration"], cfg["children"]), task_text=read(ROOT / cfg["task"]))
    else:
        if not isinstance(version, str) or not re.fullmatch(r"e[0-9]+", version) or not (ROOT / VERSIONS / version).is_dir():
            raise ValueError("unknown research version")
        if cfg["task"] != TASK:
            raise ValueError("unexpected task statement file")
        cfg = dict(cfg, image=read(ROOT / VERSIONS / version / "image.json"),
                   environment=read(environment_file(cfg)), task_text=read(ROOT / TASK))
        validate_environment(cfg["environment"])
    if not isinstance(cfg["task_text"], dict) or cfg["task_text"].keys() != {"goal", "submit"} or not all(
            isinstance(v, str) for v in cfg["task_text"].values()):
        raise ValueError("invalid task statement")
    if not isinstance(cfg["image"], dict):
        raise ValueError("expected a pinned image identity")
    identity.validate_definition(cfg["image"])
    if not isinstance(cfg["models"], dict) or not cfg["models"]:
        raise ValueError("expected named models")
    for key, model in cfg["models"].items():
        if (not isinstance(model, dict) or not MODEL_KEYS <= model.keys()
                or model.keys() - MODEL_KEYS - OPTIONAL_MODEL_KEYS):
            raise ValueError("incomplete model configuration")
        window = model.get("context_window")
        if ("context_window" in model or compact is not None) and (type(window) is not int or window < 1):
            raise ValueError("auto_compact_tokens needs each model's context_window")
        validate_billing(model)
        if model["adapter"] not in ("pi", "claude", "codex") or "fable" in json.dumps(model).lower():
            raise ValueError("disallowed model or adapter")
        ids = model["allowed_responses"]
        if model["adapter"] == "codex" and (model["provider"] != "openai" or ids != [model["model"]]):
            raise ValueError("Codex requires OpenAI and the requested model only")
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
            or not order or len(set(order)) != len(order)):
        raise ValueError("invalid case order")
    name = cfg["resources"]
    if cpu:
        overcommit = isinstance(cfg["host_guard"], dict) and "overcommit" in cfg["host_guard"]
        expected = (("e3-cpu-overcommit.json", "configs/resources/cpu-mixed-12g.json") if overcommit
                    else (Path(CPU_BATCH).name, "configs/resources/cpu-mixed.json"))
        if (path.name, name) != expected or "scheduling" in cfg or cfg["version"] != "e3":
            raise ValueError("invalid CPU host configuration")
        if overcommit:
            registered = read(ROOT / CPU_BATCH)
            if any(cfg[field] != registered[field] for field in ("cpu_layout", "machines")):
                raise ValueError("overcommit requires the registered CPU host and layout")
    elif name != "configs/resources/e0-gpu.json" or cfg["gpu"] != "shared":
        raise ValueError("shared GPU runs require the E0 GPU profile")
    profile, _ = resources.load(ROOT / name)
    if (not cpu and not profile["gpus"]) or not cfg["machines"] or not isinstance(cfg["machines"], list):
        raise ValueError("expected a GPU and machine list")
    for item in cfg["machines"]:
        if (not isinstance(item, dict) or set(item) != {"host", "cpusets", "root"}
                or item["root"] != "/var/tmp/aig-lab/<batch>/"):
            raise ValueError("invalid machine configuration")
        slots.validate_slots(profile, item["cpusets"])
    if cpu:
        cpu_host.validate(cfg, profile)
    codex = any(m["adapter"] == "codex" for m in cfg["models"].values())
    if codex or "subscription_stop_percent" in cfg:
        stop = cfg.get("subscription_stop_percent")
        if type(stop) is not int or not 0 < stop <= 100:
            raise ValueError("Codex needs a valid subscription_stop_percent")
        if (not codex or "scheduling" in cfg or len(cfg["models"]) != 1
                or any(len(item["cpusets"]) != 1 for item in cfg["machines"])):
            raise ValueError("quota review requires a single dedicated Codex slot")
    if "scheduling" in cfg:
        flash_capacity.validate(cfg, read(ROOT / "configs/batches/e3-explore-flash.json")["models"])
    return cfg, profile


def fingerprint(config, cfg):
    version = ROOT / VERSIONS / cfg["version"]
    paths = [config.resolve(), POLICY_FILE, ROOT / cfg["resources"], ROOT / "configs/billing.json"]
    if config.resolve() == ROOT / "configs/research/batch.json":
        directory = config.resolve().parent
        paths.extend(p for p in directory.rglob("*") if p.is_file())
        paths.append(ROOT / read(directory / "plan.json")["base_image"])
    else:
        paths.extend([ROOT / TASK, environment_file(cfg), version / "image.json"])
    if "overcommit" in cfg.get("host_guard", {}):
        paths.extend((ROOT / CPU_BATCH, ROOT / read(ROOT / CPU_BATCH)["resources"]))
    if "round_policy" in cfg:
        paths.append(ROOT / cfg["round_policy_file"])
    if "scheduling" in cfg:
        paths.append(ROOT / "configs/batches/e3-explore-flash.json")
    for folder in ("bench", "harness"):
        paths.extend(p for p in (ROOT / folder).rglob("*") if p.suffix in (".py", ".ts") and p.is_file())
    return {str(p.relative_to(ROOT)): run.digest(p.read_bytes()) for p in sorted(paths)}

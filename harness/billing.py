"""Personal API billing: organization check, spending ledger and cost estimates.

Keys are read from the environment named in the batch config and never written anywhere.
"""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import time
import urllib.request

from harness.common import ROOT, read


CONFIG = ROOT / "configs/billing.json"
MODELS_URL = {"anthropic": "https://api.anthropic.com/v1/models?limit=1",
              "openai": "https://api.openai.com/v1/models?limit=1"}
ORG_HEADER = {"anthropic": "anthropic-organization-id", "openai": "openai-organization"}
# Provider messages that mean the account has no credit left.
# The flag is sticky: remove the ledger line to use the account again after adding credit.
CREDIT_ERROR = re.compile(r"credit balance is too low|insufficient_quota|exceeded your current quota", re.IGNORECASE)


def load():
    cfg = read(CONFIG)
    if (not isinstance(cfg, dict) or cfg.keys() != {"ledger", "budgets_usd", "stop_margin_usd", "prices_usd_per_mtok"}
            or not isinstance(cfg["ledger"], str) or not isinstance(cfg["budgets_usd"], dict)
            or not all(isinstance(v, (int, float)) and v > 0 for v in cfg["budgets_usd"].values())
            or not isinstance(cfg["stop_margin_usd"], (int, float)) or cfg["stop_margin_usd"] < 0):
        raise ValueError("invalid billing config")
    return cfg


def account(spec):
    """Budget an API model is charged to: the Anthropic account, or the pi API provider."""
    return "anthropic" if spec["adapter"] == "claude" else spec["api"]["provider"]


def api_key(spec):
    name = spec["api"]["key_env"]
    if not os.environ.get(name):
        raise RuntimeError(f"{name} is not set")
    return os.environ[name]


def organization(spec):
    """Return the organization that owns the configured key; raise unless it is the expected one."""
    name, key = account(spec), api_key(spec)
    headers = ({"x-api-key": key, "anthropic-version": "2023-06-01"} if name == "anthropic"
               else {"Authorization": f"Bearer {key}"})
    with urllib.request.urlopen(urllib.request.Request(MODELS_URL[name], headers=headers), timeout=30) as response:
        org = response.headers.get(ORG_HEADER[name])
    if org != spec["api"]["expected_org"]:
        raise RuntimeError(f"{name} key belongs to organization {org!r}, expected {spec['api']['expected_org']!r}")
    return org


def ledger(cfg):
    return Path(os.path.expanduser(cfg["ledger"]))


@contextmanager
def locked(path):
    with open(path, "a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            handle.seek(0)
            yield handle
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def spent(cfg, name):
    """Estimated spend charged to an account so far, and whether its credit ran out."""
    total, exhausted = 0.0, False
    with locked(ledger(cfg)) as handle:
        for line in handle.read().splitlines():
            entry = json.loads(line)
            if entry["account"] == name:
                total += entry.get("usd") or 0
                exhausted = exhausted or bool(entry.get("credit_exhausted"))
    return total, exhausted


def choose(spec):
    """Billing for one run. API billing needs the ledger on this host and budget left; otherwise subscription."""
    requested = spec.get("billing")
    if requested != "api":
        return dict(requested=requested, effective="subscription")
    cfg = load()
    name = account(spec)
    budget = cfg["budgets_usd"][name]
    record = dict(requested="api", account=name, budget_usd=budget, stop_at_usd=budget - cfg["stop_margin_usd"])
    if not ledger(cfg).exists():
        return dict(record, effective="subscription", fallback="no ledger on this host")
    total, exhausted = spent(cfg, name)
    record["spent_before_usd"] = round(total, 4)
    if exhausted:
        return dict(record, effective="subscription", fallback="credit exhausted")
    if total >= record["stop_at_usd"]:
        return dict(record, effective="subscription", fallback="budget reached")
    return dict(record, effective="api", organization=organization(spec))


def tier(prices, prompt):
    return max((t for t in prices["tiers"] if prompt > t["above"] or t["above"] == 0), key=lambda t: t["above"])


def claude_cost(prices, usage):
    cache = usage.get("cache_creation") or {}
    write_1h = cache.get("ephemeral_1h_input_tokens", 0)
    write_5m = cache.get("ephemeral_5m_input_tokens", usage.get("cache_creation_input_tokens", 0) - write_1h)
    read_ = usage.get("cache_read_input_tokens", 0)
    rate = tier(prices, usage.get("input_tokens", 0) + read_ + write_5m + write_1h)
    return (usage.get("input_tokens", 0) * rate["input"] + usage.get("output_tokens", 0) * rate["output"]
            + read_ * rate["cache_read"] + write_5m * rate["cache_write_5m"] + write_1h * rate["cache_write_1h"]) / 1e6


def pi_cost(prices, usage):
    rate = tier(prices, usage.get("input", 0) + usage.get("cacheRead", 0) + usage.get("cacheWrite", 0))
    return (usage.get("input", 0) * rate["input"] + usage.get("output", 0) * rate["output"]
            + usage.get("cacheRead", 0) * rate["cache_read"] + usage.get("cacheWrite", 0) * rate["cache_write"]) / 1e6


def interrupted_claude_cost(cfg, messages):
    """Conservative cost of a Claude call that ended without a result event.

    Per-message output counts are only stream-start placeholders. The next prompt contains this
    message's output plus tool results, so prompt growth stands in for output. The last message
    has no successor and takes the largest growth seen.
    """
    # The CLI repeats a message once per content block.
    latest = {}
    for message in messages:
        if message.get("usage") and message.get("model") != "<synthetic>":
            latest[message.get("id") or id(message)] = message
    calls = list(latest.values())
    prompts = [sum(m["usage"].get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens",
                                                  "cache_creation_input_tokens")) for m in calls]
    growth = [max(0, after - before) for before, after in zip(prompts, prompts[1:])]
    growth.append(max(growth, default=0))
    return sum(claude_cost(cfg["prices_usd_per_mtok"][m["model"]],
                           dict(m["usage"], output_tokens=max(m["usage"].get("output_tokens") or 0, output)))
               for m, output in zip(calls, growth))


def call_cost(cfg, report, adapter):
    """Cost of one client call: the CLI's own total for Claude, else usage times configured prices."""
    if adapter == "claude":
        if report.get("modelUsage"):
            return sum(usage["costUSD"] for usage in report["modelUsage"].values())
        return interrupted_claude_cost(cfg, report.get("messages", []))
    return sum(pi_cost(cfg["prices_usd_per_mtok"][report["model"]], message["usage"])
               for message in report.get("messages", []) if message.get("usage"))


def settle(out, spec, billing, label):
    """Add a finished API run to the ledger. Returns (estimated USD, whether the credit ran out)."""
    cfg = load()
    calls = [read(p) for p in [out / "root" / "metrics.json", *sorted(out.glob("child-*/metrics.json"))] if p.exists()]
    try:
        usd, failure = sum(call_cost(cfg, call, spec["adapter"]) for call in calls), None
    except (KeyError, TypeError) as error:
        # Keep the run visible in the ledger even when its cost cannot be estimated.
        usd, failure = None, repr(error)[:200]
    exhausted = any(CREDIT_ERROR.search(str(call.get("error") or (call.get("text") if call.get("is_error") else "") or ""))
                    for call in calls)
    entry = dict(time=time.time(), account=billing["account"], model=spec["model"], run=label,
                 usd=None if usd is None else round(usd, 6), credit_exhausted=exhausted,
                 **({"cost_error": failure} if failure else {}))
    with locked(ledger(cfg)) as handle:
        handle.seek(0, os.SEEK_END)
        handle.write(json.dumps(entry) + "\n")
    return usd, exhausted

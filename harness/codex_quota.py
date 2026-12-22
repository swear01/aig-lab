"""Sample included Codex usage before dispatch, without starting a model thread."""

from contextlib import suppress
import json
import os
import signal
import subprocess
import tempfile
import time

from harness import codex


def _read(root, batch):
    def expired(*_):
        raise TimeoutError

    timeout = batch["preflight_seconds"]
    if type(timeout) is not int or timeout <= 0:
        raise ValueError("invalid quota timeout")
    env = {k: os.environ[k] for k in ("HOME", "PATH", "CODEX_HOME", "LANG", "USER") if k in os.environ}
    report = dict(provider_retry=batch["provider_retry"], provider_retries=[])
    with tempfile.TemporaryDirectory(dir=root) as cwd:
        cmd = ["codex", "app-server", "--stdio", "--log-dir", cwd,
               "--disable", "apps", "--disable", "plugins", "--disable", "hooks"]
        with subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, start_new_session=True) as proc:
            previous = signal.signal(signal.SIGALRM, expired)
            try:
                signal.setitimer(signal.ITIMER_REAL, timeout)
                codex.request(proc, report, 1, "initialize", clientInfo=dict(name="aig_lab", version="1"),
                              capabilities=dict(experimentalApi=True))
                codex.send(proc, method="initialized")
                account = codex.request(proc, report, 2, "account/read", refreshToken=False)
                if account["account"]["type"] != "chatgpt":
                    raise ValueError("ChatGPT login required")
                return codex.request(proc, report, 3, "account/rateLimits/read")
            finally:
                signal.setitimer(signal.ITIMER_REAL, 0)
                signal.signal(signal.SIGALRM, previous)
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)


def _snapshot(response):
    limits = response["rateLimitsByLimitId"]["codex"]
    ordinary = response["ordinaryUsageAllowed"]
    if type(ordinary) is not bool or limits.get("limitId", "codex") != "codex":
        raise ValueError("unknown Codex quota")
    snapshot = dict(ordinaryUsageAllowed=ordinary)
    for key in ("primary", "secondary"):
        if key == "secondary" and limits.get(key) is None:
            continue
        window = limits[key]
        used = window["usedPercent"]
        if type(used) is not int or not 0 <= used <= 100:
            raise ValueError("invalid Codex usage")
        data = snapshot[key] = dict(usedPercent=used)
        for field in ("windowDurationMins", "resetsAt"):
            value = window.get(field)
            if value is not None:
                if type(value) is not int or value <= 0:
                    raise ValueError("invalid Codex quota window")
                data[field] = value
    return snapshot


def record(root, batch, *, outstanding=None):
    """Append only quota counters and the gate decision. Unavailable usage never grants a run."""
    try:
        stop = batch["subscription_stop_percent"]
        if type(stop) is not int or not 0 < stop <= 100:
            raise ValueError("invalid quota threshold")
        response = _read(root, batch)
        entry = _snapshot(response)
        entry["allowed"] = entry["ordinaryUsageAllowed"] and all(
            entry[key]["usedPercent"] < stop for key in ("primary", "secondary") if key in entry)
        if "fleet" in batch:
            from harness.fleet_policy import capacity
            entry["reserved"] = batch["fleet_minimum"] if outstanding is None else outstanding
            entry["allowed"] &= (set(response["rateLimitsByLimitId"]) == {"codex"}
                and capacity(entry, batch["fleet_epoch"], batch["fleet"]["quota"], entry["reserved"]))
        entry["subscription_stop_percent"] = stop
    except Exception as error:
        # CLI output, account details and exception text are never quota evidence.
        entry = dict(allowed=False, error=type(error).__name__)
    entry["time"] = time.time()
    fd = os.open(root / "codex-quota.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a") as log:
        print(json.dumps(entry), file=log)
    return entry["allowed"]

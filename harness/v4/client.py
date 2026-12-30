"""Subscription-only Freehand with a shared quota stop. Quota checks never start a thread."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time

from agentq.freehand import codex


def available(root, plan):
    """Read account counters using the same clean client database as a task."""
    env = {k: os.environ[k] for k in ("HOME", "PATH", "LANG", "USER") if k in os.environ}
    retry = dict(provider_retry=dict(max_retries=0), provider_retries=[])
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        cmd = ["codex", "app-server", "--stdio", "--log-dir", tmp,
               "--disable", "apps", "--disable", "plugins", "--disable", "hooks", "--disable", "guardian_approval",
               "-c", "sqlite_home=" + json.dumps(tmp), "-c", 'forced_login_method="chatgpt"']
        codex.blank(cmd, Path(tmp), env)
        with subprocess.Popen(cmd, cwd=tmp, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL) as proc:
            codex.request(proc, retry, 1, "initialize", clientInfo=dict(name="aig_lab", version="1"),
                          capabilities=dict(experimentalApi=True))
            codex.send(proc, method="initialized")
            account = codex.request(proc, retry, 2, "account/read", refreshToken=False)
            quota = codex.request(proc, retry, 3, "account/rateLimits/read")
            proc.stdin.close()
            data = quota["rateLimits"]
            values = [data[k]["usedPercent"] for k in ("primary", "secondary") if data.get(k)]
            return (account["account"]["type"] == "chatgpt" and quota["ordinaryUsageAllowed"] is True
                    and bool(values) and all(type(v) is int and 0 <= v < plan["stop_percent"] for v in values))


class Guarded(codex.Conversation):
    def __init__(self, settings, tools, proc):
        super().__init__(settings, tools, proc)
        if "shell" in settings:
            tools.program = settings["shell"]

    def emit(self, **event):
        super().emit(**event, observed_at=time.time(), responses_seen=self.count)

    def full(self):
        return not self.windows or any(not 0 <= w["usedPercent"] < self.settings["gate"]["stop_percent"]
                                       for w in self.windows.values())

    def limits(self, found):
        if self.full_snapshot(found) or not (self.windows or found.get("primary") or found.get("secondary")):
            Path(self.settings["gate"]["marker"]).touch()
        super().limits(found)

    def full_snapshot(self, found):
        return any((found.get(k) or {}).get("usedPercent", 0) >= self.settings["gate"]["stop_percent"]
                   for k in ("primary", "secondary"))

    def begin(self, prompt):
        if Path(self.settings["gate"]["marker"]).exists():
            raise codex.Ended("usage limit: batch paused")
        super().begin(prompt)

    def fail(self, error):
        if error.get("codexErrorInfo") in codex.LIMITS:
            Path(self.settings["gate"]["marker"]).touch()
        super().fail(error)


if __name__ == "__main__":
    codex.main(Guarded)

"""Run many Claude agents on a subscription against a broker, to test the infrastructure under real model load.

Results never count as research data. Opening stops at the first usage limit, and paid overage ends the run at once.
"""

import argparse
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import time

from .client import Client, Rejected

ROOT = Path(__file__).resolve().parents[1]
FIELDS = {"purpose", "client", "model", "effort", "auto_compact_tokens", "system_prompt", "image", "agents",
          "stagger_seconds", "task_seconds", "tool_calls", "hold_seconds", "max_retries", "tools", "tasks"}
TEXTS = {"shell": str, "wait": str, "wrap_up": str, "closed": str, "grace_calls": int}


def load(path):
    cfg = json.loads(path.read_text())
    if not isinstance(cfg, dict) or cfg.keys() != FIELDS:
        raise ValueError(f"agent configuration needs exactly {sorted(FIELDS)}")
    if not _typed(cfg["tools"], TEXTS):
        raise ValueError(f"tools needs exactly {sorted(TEXTS)}")
    if not isinstance(cfg["tasks"], list) or not cfg["tasks"] or \
            not all(_typed(task, dict(name=str, prompt=str, answer=str)) for task in cfg["tasks"]):
        raise ValueError("tasks must be a list of objects with name, prompt and answer as strings")
    if "fable" in cfg["model"].lower():
        raise ValueError("disallowed model")
    return cfg


def _typed(value, fields):
    return isinstance(value, dict) and value.keys() == fields.keys() and \
        all(type(value[name]) is kind for name, kind in fields.items())


def command(cfg, socket, task):
    env = dict(AGENTQ_SOCKET=str(socket), AGENTQ_TASK=task, AGENTQ_TOOLS=json.dumps(cfg["tools"]),
               AGENTQ_CALLS=str(cfg["tool_calls"]), AGENTQ_HOLD=str(cfg["hold_seconds"]), PYTHONPATH=str(ROOT))
    mcp = {"mcpServers": {"lab": dict(type="stdio", command=sys.executable, args=["-m", "agentq.mcp"], env=env)}}
    return [cfg["client"], "-p", "--restricted", "--permission-mode", "dontAsk", "--model", cfg["model"],
            "--effort", cfg["effort"], "--setting-sources", "project", "--strict-mcp-config",
            "--mcp-config", json.dumps(mcp), "--disable-slash-commands", "--no-session-persistence", "--tools", "",
            "--allowedTools", "mcp__lab__shell,mcp__lab__wait", "--system-prompt", cfg["system_prompt"],
            "--output-format", "stream-json", "--verbose"]


def environment(cfg):
    env = {key: value for key, value in os.environ.items() if not key.startswith(("ANTHROPIC_", "CLAUDE_"))}
    # A held call may be silent for as long as the MCP server holds it.
    margin = str(int((cfg["hold_seconds"] + 120) * 1000))
    return env | dict(CLAUDE_CODE_DISABLE_AUTO_MEMORY="1", CLAUDE_CODE_DISABLE_TERMINAL_TITLE="1",
                      CLAUDE_CODE_AUTO_COMPACT_WINDOW=str(cfg["auto_compact_tokens"]),
                      CLAUDE_CODE_MAX_RETRIES=str(cfg["max_retries"]), CLAUDE_CODE_MCP_AUTO_BACKGROUND_MS="0",
                      CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT=margin, MCP_TOOL_TIMEOUT=margin)


class Run:
    """Collects one agent's event stream."""

    def __init__(self, fleet):
        self.fleet, self.usage, self.requests, self.text = fleet, {}, set(), ""
        self.error, self.retries, self.peak, self.compactions = None, 0, 0, 0

    def event(self, obj):
        kind, cfg = obj.get("type"), self.fleet.cfg
        if kind == "system" and obj.get("subtype") == "init":
            if obj.get("apiKeySource") != "none":
                self.fleet.halt("client is not using the subscription", kill=True)
            if obj.get("model") != cfg["model"] or set(obj.get("tools", [])) != {"mcp__lab__shell", "mcp__lab__wait"}:
                self.fleet.halt(f"unexpected model or tools: {obj.get('model')} {obj.get('tools')}", kill=True)
        elif kind == "system" and obj.get("subtype") == "api_retry":
            self.retries += 1
            if obj.get("error_status") == 429 or re.search("rate.?limit", str(obj.get("error")), re.I):
                self.fleet.halt("provider rate limit")
        elif kind == "system" and obj.get("subtype") == "compact_boundary":
            self.compactions += 1
        elif kind == "rate_limit_event":
            info = obj.get("rate_limit_info", {})
            self.fleet.limits[info.get("rateLimitType")] = info
            if info.get("isUsingOverage"):
                self.fleet.halt("subscription switched to paid overage", kill=True)
            elif info.get("status") == "rejected":
                self.fleet.halt("subscription limit reached")
        elif kind == "assistant":
            msg = obj["message"]
            usage = msg.get("usage") or {}
            size = sum(usage.get(name) or 0 for name in
                       ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
            self.peak = max(self.peak, size)
            self.requests.add(msg.get("id"))
        elif kind == "result":
            self.text, self.usage = obj.get("result") or "", obj.get("usage") or {}
            if obj.get("is_error"):
                self.error = f"{obj.get('subtype')}: {self.text[:200]}"


class Fleet:
    def __init__(self, cfg, socket, out, prefix, total):
        self.cfg, self.socket, self.out, self.prefix, self.total = cfg, socket, out, prefix, total
        self.client = Client(socket, patience=60)
        self.lock, self.stop = threading.RLock(), threading.Event()
        self.next, self.reason, self.limits, self.procs, self.rows = 0, None, {}, set(), []

    def halt(self, reason, kill=False):
        """Open no new task. Running ones finish, unless they could cost money."""
        with self.lock:
            self.reason = self.reason or reason
            self.stop.set()
            if kill:
                for proc in self.procs:
                    proc.kill()

    def worker(self, number):
        self.stop.wait(number * self.cfg["stagger_seconds"])
        while not self.stop.is_set():
            with self.lock:
                index = self.next
                if index >= self.total or self.stop.is_set():
                    return
                self.next += 1
            task, spec = f"{self.prefix}-{index}", self.cfg["tasks"][index % len(self.cfg["tasks"])]
            try:
                row = self.solve(task, spec)
            except Exception as error:  # Keep the row; losing it would hide a failure from the summary.
                row = dict(task=task, name=spec["name"], outcome="infrastructure", error=f"runner: {error!r}")
            with self.lock:
                self.rows.append(row)
                with open(self.out / "runs.jsonl", "a") as file:
                    file.write(json.dumps(row) + "\n")

    def solve(self, task, spec):
        end = time.monotonic() + self.cfg["task_seconds"]
        while True:
            try:
                self.client.call("POST", "/tasks", id=task, image=self.cfg["image"])
                break
            except Rejected as error:
                if time.monotonic() >= end:
                    self.halt(f"no task could open for {self.cfg['task_seconds']} s: {error}")
                if error.status != 503 or self.stop.wait(2):
                    return dict(task=task, name=spec["name"], outcome="not opened", error=str(error))
        try:
            played = self.play(task, spec)
        finally:  # An open task would keep its container and its share of RAM.
            end = self.client.call("POST", f"/tasks/{task}/finish")
        if not played:
            return dict(task=task, name=spec["name"], outcome="not opened", error=self.reason)
        run, code, wall, late = played
        found = re.findall(r"ANSWER:[\s`*]*([^\s`*]+)", run.text)
        right = bool(found) and found[-1].replace(",", "").rstrip(".") == spec["answer"]
        outcome = ("infrastructure" if end["state"] == "infrastructure" else "timeout" if late else
                   "client error" if code or run.error else "correct" if right else "wrong")
        return dict(task=task, name=spec["name"], outcome=outcome, error=run.error, closed=end["reason"], exit=code, wall=wall,
                    requests=len(run.requests), retries=run.retries, context_peak=run.peak, compactions=run.compactions,
                    usage=run.usage, broker=end)

    def play(self, task, spec):
        """Run one client to its end, or return None if the run was stopped first."""
        self.client.call("POST", f"/tasks/{task}/usage", active=True)
        run, start, late = Run(self), time.monotonic(), threading.Event()
        with open(self.out / f"{task}.jsonl", "w") as log, open(self.out / f"{task}.err", "w") as err:
            with self.lock:  # halt takes the same lock, so it sees every client and none starts after it.
                proc = None if self.stop.is_set() else subprocess.Popen(
                    command(self.cfg, self.socket, task), cwd=self.out, env=environment(self.cfg),
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err, text=True)
                self.procs |= {proc} - {None}
            if not proc:
                return None
            timer = threading.Timer(self.cfg["task_seconds"], lambda: (late.set(), proc.kill()))
            timer.start()
            try:
                try:
                    proc.stdin.write(spec["prompt"])
                    proc.stdin.close()
                except BrokenPipeError:
                    pass  # The exit code tells why the client ended.
                for line in proc.stdout:
                    log.write(line)
                    try:
                        run.event(json.loads(line))
                    except json.JSONDecodeError:
                        run.error = "unreadable client output"
                code = proc.wait()
            finally:
                timer.cancel()
                proc.kill()
                with self.lock:
                    self.procs.discard(proc)
        return run, code, time.monotonic() - start, late.is_set()

    def run(self):
        start = time.monotonic()
        threads = [threading.Thread(target=self.worker, args=(n,)) for n in range(self.cfg["agents"])]
        for thread in threads:
            thread.start()
        peak = dict(tasks=0, clients_mib=0)
        while any(thread.is_alive() for thread in threads):
            try:
                status = self.client.call("GET", "/status")
            except (OSError, Rejected) as error:
                status = dict(error=str(error))
            status |= dict(time=time.time(), clients_mib=self.client_memory())
            peak["tasks"] = max(peak["tasks"], status.get("tasks", 0))
            peak["clients_mib"] = max(peak["clients_mib"], status["clients_mib"])
            with open(self.out / "status.jsonl", "a") as file:
                file.write(json.dumps(status) + "\n")
            time.sleep(2)
        return self.summary(time.monotonic() - start, peak)

    def client_memory(self):
        """Proportional RAM of the model clients, without their children."""
        total = 0
        with self.lock:
            pids = [proc.pid for proc in self.procs]
        for pid in pids:
            try:
                text = Path(f"/proc/{pid}/smaps_rollup").read_text()
                total += int(re.search(r"^Pss:\s+(\d+)", text, re.M).group(1)) / 1024
            except (OSError, AttributeError):
                pass
        return total

    def summary(self, wall, peak):
        done = [row for row in self.rows if "broker" in row]
        tokens = {}
        for row in done:
            for name, value in row["usage"].items():
                if type(value) is int:
                    tokens[name] = tokens.get(name, 0) + value
        outcomes = [row["outcome"] for row in self.rows]
        jobs = [row["broker"] for row in done]
        return dict(wall_seconds=wall, tasks=len(self.rows), tasks_per_hour=3600 * len(done) / wall,
                    outcomes={name: outcomes.count(name) for name in sorted(set(outcomes))}, halted=self.reason,
                    peak_tasks=peak["tasks"], peak_clients_mib=peak["clients_mib"], tokens=tokens, limits=self.limits,
                    max_context=max((row["context_peak"] for row in done), default=0),
                    retries=sum(row["retries"] for row in done),
                    cpu_seconds=sum(job["cpu_seconds"] for job in jobs),
                    queue_seconds=sum(job["queue_seconds"] for job in jobs),
                    promotions=sum(wait["lane"] == "heavy" for job in jobs for wait in job["waits"]),
                    oom_kills=sum(job["oom_kills"] for job in jobs))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--socket", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--prefix", required=True, help="unique per run; becomes part of each task id")
    parser.add_argument("--agents", type=int, help="override the configured concurrency")
    parser.add_argument("--total", required=True, type=int, help="number of tasks to open")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", args.prefix) or len(f"{args.prefix}-{args.total}") > 64:
        parser.error("--prefix must be short and use only letters, digits, dots, dashes and underscores")
    cfg = load(args.config)
    cfg["agents"] = args.agents or cfg["agents"]
    os.umask(0o077)
    args.out.mkdir(parents=True)
    (args.out / "config.json").write_text(json.dumps(cfg, indent=1) + "\n")
    fleet = Fleet(cfg, args.socket.resolve(), args.out.resolve(), args.prefix, args.total)
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: fleet.halt("interrupted", kill=True))
    summary = fleet.run()
    (args.out / "summary.json").write_text(json.dumps(summary, indent=1) + "\n")
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()

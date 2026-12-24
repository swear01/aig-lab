"""Run many Claude agents on a subscription against a broker, to test the infrastructure under real model load.

The number of agents follows the load: it grows while work starts promptly and shrinks when work queues too long
or the provider throttles. Running agents are never stopped for this; only the opening of tasks changes.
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
from .policy import percentile

ROOT = Path(__file__).resolve().parents[1]
FIELDS = {"purpose", "client", "model", "effort", "auto_compact_tokens", "system_prompt", "image", "scale",
          "stagger_seconds", "task_seconds", "tool_calls", "hold_seconds", "max_retries", "tools", "tasks"}
SCALE = {"start": int, "max": int, "every_seconds": int, "grow": (int, float), "grow_settled": (int, float),
         "queue_low_seconds": (int, float), "queue_high_seconds": (int, float), "cpu_busy": (int, float),
         "throttle_seconds": int}
CACHE = ("rewrites", "rewritten_tokens", "written_5m_tokens")
TEXTS = {"shell": str, "wait": str, "wrap_up": str, "closed": str, "grace_calls": int}


def load(path):
    cfg = json.loads(path.read_text())
    if not isinstance(cfg, dict) or cfg.keys() != FIELDS:
        raise ValueError(f"agent configuration needs exactly {sorted(FIELDS)}")
    if not typed(cfg["tools"], TEXTS):
        raise ValueError(f"tools needs exactly {sorted(TEXTS)}")
    check_scale(cfg["scale"])
    if not isinstance(cfg["tasks"], list) or not cfg["tasks"] or \
            not all(typed(task, dict(name=str, prompt=str, answer=str)) for task in cfg["tasks"]):
        raise ValueError("tasks must be a list of objects with name, prompt and answer as strings")
    if "fable" in cfg["model"].lower():
        raise ValueError("disallowed model")
    return cfg


def check_scale(scale):
    if not typed(scale, SCALE) or not all(0 < value < float("inf") for value in scale.values()) or scale["start"] > scale["max"] or \
            scale["queue_low_seconds"] > scale["queue_high_seconds"] or scale["cpu_busy"] > 1:
        raise ValueError(f"scale needs exactly {sorted(SCALE)}, all positive and in a sensible order")


def typed(value, fields):
    return isinstance(value, dict) and value.keys() == fields.keys() and \
        all(type(value[name]) in (kind if isinstance(kind, tuple) else (kind,)) for name, kind in fields.items())


def resize(target, scale, load):
    """The number of agents for the next period, from how long work had to queue for a slot, CPU or RAM.

    load: agents (most seen running), queue (p95) and oldest (longest open wait) in seconds, cpu (busy share), room (the
    broker kept admitting work and had RAM left), throttled (the provider limited requests recently), settled (the limit
    was met before, so growth is slow).
    """
    if load["throttled"] or load["agents"] > target:
        return target  # In the second case an earlier reduction has not taken effect yet.
    if max(load["queue"], load["oldest"]) > scale["queue_high_seconds"]:
        return max(min(scale["start"], target), round(target / (1 + scale["grow"])))
    if load["queue"] > scale["queue_low_seconds"] or load["cpu"] >= scale["cpu_busy"] or not load["room"] \
            or load["agents"] < target:
        return target  # More agents would only queue, or the present number has not been tried yet.
    return min(scale["max"], target + max(1, round(target * scale["grow_settled" if load["settled"] else "grow"])))


def command(cfg, module, tools, **env):
    """The client may use only these tools of one MCP server, which runs this module."""
    mcp = {"mcpServers": {"lab": dict(type="stdio", command=sys.executable, args=["-m", module],
                                      env=env | dict(PYTHONPATH=str(ROOT)))}}
    return [cfg["client"], "-p", "--restricted", "--permission-mode", "dontAsk", "--model", cfg["model"],
            "--effort", cfg["effort"], "--setting-sources", "project", "--strict-mcp-config",
            "--mcp-config", json.dumps(mcp), "--disable-slash-commands", "--no-session-persistence", "--tools", "",
            "--allowedTools", ",".join(tools), "--system-prompt", cfg["system_prompt"],
            "--output-format", "stream-json", "--verbose"]


def environment(cfg, home=None):
    env = {key: value for key, value in os.environ.items() if not key.startswith(("ANTHROPIC_", "CLAUDE_"))}
    # A held call may be silent for as long as the MCP server holds it.
    margin = str(int((cfg["hold_seconds"] + 120) * 1000))
    if home:  # Clients take turns to lock and rewrite ~/.claude.json, which is slow on a network home.
        env |= dict(HOME=str(home), XDG_CACHE_HOME=str(home / "cache"))
    # The client must never go on with another model: not after a refusal, not when the model is overloaded or
    # unavailable, and not for work in the background. tests/test_agentq_model.py checks this with the real client.
    env |= dict(CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK="1", CLAUDE_CODE_NO_MODEL_FALLBACK="1")
    env |= {f"ANTHROPIC_DEFAULT_{family}_MODEL": cfg["model"] for family in ("HAIKU", "SONNET", "OPUS", "FABLE")}
    return env | dict(CLAUDE_CODE_DISABLE_AUTO_MEMORY="1", CLAUDE_CODE_DISABLE_TERMINAL_TITLE="1",
                      CLAUDE_CODE_AUTO_COMPACT_WINDOW=str(cfg["auto_compact_tokens"]),
                      CLAUDE_CODE_MAX_RETRIES=str(cfg["max_retries"]), CLAUDE_CODE_MCP_AUTO_BACKGROUND_MS="0",
                      CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT=margin, MCP_TOOL_TIMEOUT=margin)


class Run:
    """Collects one agent's event stream."""

    def __init__(self, fleet):
        self.fleet, self.usage, self.requests, self.text = fleet, {}, set(), ""
        self.error, self.retries, self.peak, self.compactions = None, 0, 0, 0
        self.ended, self.proc = False, None
        self.cached, self.cache = 0, dict.fromkeys(CACHE, 0)

    def event(self, obj):
        kind, cfg = obj.get("type"), self.fleet.cfg
        if kind == "system" and obj.get("subtype") == "init":
            if obj.get("apiKeySource") != "none":
                self.fleet.halt("client is not using the subscription", kill=True)
            found = {name: obj.get(name) for name in ("model", "tools", "mcp_servers", "skills", "slash_commands",
                                                      "plugins", "additional_directories")}
            foreign = [plugin for plugin in found["plugins"] or [] if plugin.get("path") != "builtin"]
            if found["model"] != cfg["model"] or sorted(found["tools"] or []) != sorted(self.fleet.tools) or \
                    [server.get("name") for server in found["mcp_servers"] or []] != ["lab"] or \
                    found["skills"] or found["slash_commands"] or foreign or found["additional_directories"]:
                self.fleet.halt(f"unexpected model or tools: {found}", kill=True)
        elif kind == "system" and obj.get("subtype") == "api_retry":
            self.retries += 1
            if obj.get("error_status") == 429 or re.search("rate.?limit", str(obj.get("error")), re.I):
                self.fleet.throttle()  # An exhausted subscription is reported by its own event.
        elif kind == "system" and obj.get("subtype") == "compact_boundary":
            self.compactions += 1
            self.cached = 0  # The next request has a new, shorter prefix.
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
            if msg.get("id") not in self.requests:  # One request arrives as several events.
                self._cache(usage)
            self.requests.add(msg.get("id"))
        elif kind == "result":
            self.ended = True
            self.text, self.usage = obj.get("result") or "", obj.get("usage") or {}
            if obj.get("is_error"):
                self.error = f"{obj.get('subtype')}: {self.text[:200]}"
                if re.search(r"\b429\b|(rate|usage|session|weekly)[ _]?limit", self.text, re.I):
                    self.fleet.halt("provider limit ended an agent")  # Retries were not enough.

    def close(self):
        """The client has ended."""

    def _cache(self, usage):
        """A request normally reads all that earlier ones cached. Reading much less means that the cache expired."""
        read, written = usage.get("cache_read_input_tokens") or 0, usage.get("cache_creation_input_tokens") or 0
        if read < 0.9 * self.cached:
            self.cache["rewrites"] += 1
            self.cache["rewritten_tokens"] += min(written, self.cached - read)
        self.cached = read + written
        split = usage.get("cache_creation") or {}
        short = split.get("ephemeral_5m_input_tokens")
        if short is None:  # Without a breakdown, assume the short lifetime, as harness/billing.py does.
            short = max(0, written - (split.get("ephemeral_1h_input_tokens") or 0))
        self.cache["written_5m_tokens"] += short


class Fleet:
    tools = "mcp__lab__shell", "mcp__lab__wait"

    def __init__(self, cfg, socket, out, prefix, total, fixed=None, home=None):
        self.cfg, self.socket, self.out, self.prefix, self.total = cfg, socket, out, prefix, total
        self.client = Client(socket, patience=60)
        self.lock, self.stop = threading.RLock(), threading.Event()
        self.reason, self.limits, self.procs, self.rows = None, {}, set(), []
        self.fixed, self.home = fixed, home
        self.target, self.throttles, self.settled = fixed or cfg["scale"]["start"], 0, False
        self.running = 0  # Agents of this run; the broker may serve others too.
        self.crowded = False  # Whether some work has already queued for too long.
        self.throttled = self.halved = float("-inf")

    def halt(self, reason, kill=False):
        """Open no new task. Running ones finish, unless they could cost money."""
        with self.lock:
            self.reason = self.reason or reason
            self.stop.set()
            if kill:
                for proc in self.procs:
                    proc.kill()

    def throttle(self):
        """Pause opening, and halve the target once per burst; all agents hit the same limit at about the same time."""
        with self.lock:
            now = time.monotonic()
            if now - self.halved >= self.cfg["scale"]["throttle_seconds"]:
                self.throttles, self.halved, self.settled = self.throttles + 1, now, True
                self.target = self.fixed or max(1, self.target // 2)
            self.throttled = now

    def limited(self):
        return time.monotonic() - self.throttled < self.cfg["scale"]["throttle_seconds"]

    # A subclass replaces these to run other tasks.

    def more(self):
        """Called when all tasks have been opened. May wait, add to self.total and return True to be called again."""
        return False

    def pick(self, index):
        """The id and description of a task."""
        return f"{self.prefix}-{index}", self.cfg["tasks"][index % len(self.cfg["tasks"])]

    def prepare(self, task, spec):
        """Fill the new container."""

    def command(self, task, spec):
        return command(self.cfg, "agentq.mcp", self.tools, AGENTQ_SOCKET=str(self.socket), AGENTQ_TASK=task,
                       AGENTQ_TOOLS=json.dumps(self.cfg["tools"]), AGENTQ_CALLS=str(self.cfg["tool_calls"]),
                       AGENTQ_HOLD=str(self.cfg["hold_seconds"]))

    def environment(self, task):
        return environment(self.cfg, self.home)

    def follow(self, task, spec):
        return Run(self)

    def outcome(self, spec, run, code, late):
        if late or code or run.error:
            return "timeout" if late else "client error"
        found = re.findall(r"ANSWER:[\s`*]*([^\s`*]+)", run.text)
        return "correct" if found and found[-1].replace(",", "").rstrip(".") == spec["answer"] else "wrong"

    def worker(self, index):
        task, spec = f"{self.prefix}-{index}", None
        try:
            task, spec = self.pick(index)
            row = self.solve(task, spec)
        except Exception as error:  # Keep the row; losing it would hide a failure from the summary.
            row = dict(task=task, name=spec and spec["name"], outcome="infrastructure", error=f"runner: {error!r}")
            if not spec:
                self.halt(f"task {index} cannot be described: {error!r}")  # Nor can the others, most likely.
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
            self.prepare(task, spec)
            played = self.play(task, spec)
        finally:  # An open task would keep its container and its share of RAM.
            end = self.client.call("POST", f"/tasks/{task}/finish")
        if not played:
            return dict(task=task, name=spec["name"], outcome="not opened", error=self.reason)
        run, code, wall, late = played
        outcome = "infrastructure" if end["state"] == "infrastructure" else self.outcome(spec, run, code, late)
        return dict(task=task, name=spec["name"], outcome=outcome, error=run.error, closed=end["reason"], exit=code, wall=wall,
                    requests=len(run.requests), retries=run.retries, context_peak=run.peak, compactions=run.compactions,
                    usage=run.usage, cache=run.cache, broker=end)

    def play(self, task, spec):
        """Run one client to its end, or return None if the run was stopped first."""
        self.client.call("POST", f"/tasks/{task}/usage", active=True)
        run = self.follow(task, spec)
        try:
            return self.attend(run, task, spec)
        finally:
            run.close()

    def attend(self, run, task, spec):
        start, late = time.monotonic(), threading.Event()
        with open(self.out / f"{task}.jsonl", "w") as log, open(self.out / f"{task}.err", "w") as err:
            with self.lock:  # halt takes the same lock, so it sees every client and none starts after it.
                proc = None if self.stop.is_set() else subprocess.Popen(
                    self.command(task, spec), cwd=self.out, env=self.environment(task),
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err, text=True)
                self.procs |= {proc} - {None}
                run.proc = proc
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
                    if '"content_block_delta"' not in line:  # The whole message follows.
                        log.write(line)
                    try:
                        run.event(json.loads(line))
                    except json.JSONDecodeError:
                        run.error = "unreadable client output"
                    if run.ended:
                        break
                code = self.leave(proc) if run.ended else proc.wait()
            finally:
                timer.cancel()
                proc.kill()
                proc.stdout.close()
                with self.lock:
                    self.procs.discard(proc)
        return run, code, time.monotonic() - start, late.is_set()

    @staticmethod
    def leave(proc):
        """The answer is complete. A client that is slow to clean up must not keep its container."""
        try:
            return proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.terminate()  # Lets it release its locks; attend() kills it if this is not enough.
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            pass
        return 0

    def run(self):
        start, scale = time.monotonic(), self.cfg["scale"]
        opener = threading.Thread(target=self.open)
        opener.start()
        peak, seen, period = dict(tasks=0, clients_mib=0), [], start
        while opener.is_alive():
            try:
                status = self.client.call("GET", f"/status?window={scale['every_seconds']}")
                status["agents"] = self.running
                seen.append(status)
                self.crowded = not self.fixed and status["queue"]["oldest"] > scale["queue_high_seconds"]
            except (OSError, Rejected) as error:
                status = dict(error=str(error))
            if time.monotonic() - period >= scale["every_seconds"]:
                self.adapt(seen)
                seen, period = seen[-1:], time.monotonic()
            status = status | dict(time=time.time(), clients_mib=self.client_memory(), target=self.target)
            peak["tasks"] = max(peak["tasks"], status.get("tasks", 0))
            peak["clients_mib"] = max(peak["clients_mib"], status["clients_mib"])
            with open(self.out / "status.jsonl", "a") as file:
                file.write(json.dumps(status) + "\n")
            time.sleep(2)
        return self.summary(time.monotonic() - start, peak)

    def open(self):
        """Start one agent at a time while fewer than the target are running and nothing says that more would wait."""
        threads, index = [], 0
        while not self.stop.is_set():
            threads = [thread for thread in threads if thread.is_alive()]
            self.running = len(threads)
            if index >= self.total:
                try:
                    if not self.more():
                        break
                except Exception as error:  # Without this the other tasks would silently be missing.
                    self.halt(f"cannot tell whether more tasks follow: {error!r}")
                continue
            if len(threads) >= self.target or self.crowded or self.limited():
                self.stop.wait(0.1)
                continue
            threads.append(threading.Thread(target=self.worker, args=(index,)))
            threads[-1].start()
            index += 1
            self.stop.wait(self.cfg["stagger_seconds"])
        for thread in threads:
            thread.join()

    def adapt(self, seen):
        """Set the target from the broker's reports of the last period."""
        if len(seen) < 2:
            return  # The broker did not answer, so nothing is known about the load.
        first, last = seen[0]["cpu"], seen[-1]["cpu"]
        load = dict(agents=max(status["agents"] for status in seen),
                    queue=seen[-1]["queue"]["p95"], oldest=max(status["queue"]["oldest"] for status in seen),
                    cpu=(last["busy"] - first["busy"]) / max(1, last["total"] - first["total"]),
                    room=all(status["admitting"] and status["free_mib"] > 0 for status in seen))
        with self.lock:
            load |= dict(throttled=self.limited(), settled=self.settled)
            before = self.target
            self.target = after = self.fixed or resize(before, self.cfg["scale"], load)
            self.settled |= after < before
        with open(self.out / "scale.jsonl", "a") as file:
            file.write(json.dumps(load | dict(time=time.time(), before=before, after=after)) + "\n")

    @staticmethod
    def _waits(jobs, lane):
        times = [wait["end"] - wait["start"] for job in jobs for wait in job["waits"]
                 if wait["lane"] == lane and wait["end"] is not None]
        return dict(count=len(times)) | {f"p{share}": percentile(times, share / 100) for share in (50, 95, 100) if times}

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
                    target=self.target, throttles=self.throttles,
                    peak_tasks=peak["tasks"], peak_clients_mib=peak["clients_mib"], tokens=tokens, limits=self.limits,
                    max_context=max((row["context_peak"] for row in done), default=0),
                    retries=sum(row["retries"] for row in done),
                    cpu_seconds=sum(job["cpu_seconds"] for job in jobs),
                    queue_seconds=sum(job["queue_seconds"] for job in jobs),
                    waits={lane: self._waits(jobs, lane) for lane in ("light", "heavy")},
                    cache={name: sum(row["cache"][name] for row in done) for name in CACHE},
                    promotions=sum(wait["lane"] == "heavy" for job in jobs for wait in job["waits"]),
                    oom_kills=sum(job["oom_kills"] for job in jobs))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--socket", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--prefix", required=True, help="unique per run; becomes part of each task id")
    parser.add_argument("--agents", type=int, help="fixed number of agents instead of the configured scaling")
    parser.add_argument("--client-home", type=Path, help="local directory to use as the clients' HOME")
    parser.add_argument("--total", required=True, type=int, help="number of tasks to open")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", args.prefix) or len(f"{args.prefix}-{args.total}") > 64:
        parser.error("--prefix must be short and use only letters, digits, dots, dashes and underscores")
    if args.agents is not None and args.agents < 1:
        parser.error("--agents must be positive")
    cfg = load(args.config)
    os.umask(0o077)
    args.out.mkdir(parents=True)
    (args.out / "config.json").write_text(json.dumps(cfg | dict(fixed_agents=args.agents), indent=1) + "\n")
    fleet = Fleet(cfg, args.socket.resolve(), args.out.resolve(), args.prefix, args.total, args.agents, args.client_home and args.client_home.resolve())
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: fleet.halt("interrupted", kill=True))
    summary = fleet.run()
    (args.out / "summary.json").write_text(json.dumps(summary, indent=1) + "\n")
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()

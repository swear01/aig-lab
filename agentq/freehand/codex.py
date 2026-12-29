"""Lets the Freehand runner use the Codex client: python3 -m agentq.freehand.codex SETTINGS < PROMPT

Runs one conversation through `codex app-server` with the tools of the task only, and reports it in the events that the
runner reads from Claude Code, so that both clients share budgets, audits and records. The tool server runs in this
process. The client's own items are written out as well. SETTINGS is JSON; see Freehand.command.
"""

import json
import os
from pathlib import Path
import subprocess
import sys
import time

from harness.codex import request, send, usage_delta

from ..client import Client
from .tools import Tools

REFUSALS = "cyberPolicy", "bioPolicy", "misalignmentPolicyViolation"
FLAGGED = "flagged as potentially violating"  # The safeguards also answer with an error of the general kind.
LIMITS = "usageLimitExceeded", "rateLimitExceeded"


class Ended(Exception):
    """The conversation cannot go on."""


class Conversation:
    def __init__(self, settings, tools, proc):
        self.settings, self.tools, self.proc = settings, tools, proc
        self.model, self.email, self.seen = settings["model"], None, False
        self.count, self.previous, self.windows, self.credits, self.text = 0, {}, {}, False, ""
        self.retry = dict(provider_retry=dict(max_retries=settings["max_retries"]), provider_retries=[])

    def emit(self, **event):
        line = json.dumps(event)
        self.seen |= bool(self.email) and self.email in line
        print(line, flush=True)

    def response(self, stop, usage):
        """One answer of the model, in the form of the other client."""
        self.count += 1
        name = f"response-{self.count}"
        self.emit(type="stream_event", event=dict(type="message_start", message=dict(id=name, model=self.model)))
        self.emit(type="stream_event", event=dict(type="message_delta", delta=dict(stop_reason=stop), usage=usage))
        self.emit(type="assistant", message=dict(id=name, model=self.model, usage=usage))

    def limits(self, found):
        """The subscription's windows. Credits would be used once a window is full, and they are paid."""
        for name in ("primary", "secondary"):
            if (found.get(name) or {}).get("usedPercent") is not None:
                self.windows[name] = found[name]
        if found.get("credits"):
            self.credits = bool(found["credits"].get("hasCredits") or found["credits"].get("unlimited"))
        full = self.full()
        self.emit(type="rate_limit_event", rate_limit_info=dict(
            rateLimitType="codex", status="rejected" if full else "allowed", isUsingOverage=full and self.credits, windows=self.windows))

    def full(self):
        """Percentages are whole numbers. With credits stop one earlier, since answers under way would be paid."""
        return any(window["usedPercent"] >= (99 if self.credits else 100) for window in self.windows.values())

    def fail(self, error):
        info = error.get("codexErrorInfo")
        if info in REFUSALS or FLAGGED in str(error.get("message")):
            self.response("refusal", dict(output_tokens=0))
        raise Ended(f"{'usage limit: ' if info in LIMITS else ''}{info}: {error.get('message')}")

    def start(self):
        s, ask = self.settings, lambda *args, **params: request(self.proc, self.retry, *args, **params)
        ask(1, "initialize", clientInfo=dict(name="aig_lab", version="1"), capabilities=dict(experimentalApi=True))
        send(self.proc, method="initialized")
        account = ask(2, "account/read", refreshToken=False).get("account") or {}
        self.email = account.get("email")
        quota = ask(3, "account/rateLimits/read")
        specs = [dict(type="function", **tool) for tool in self.tools.tools()]
        thread = ask(4, "thread/start", model=self.model, ephemeral=True, environments=[], baseInstructions=s["system_prompt"],
                     developerInstructions="", isolatedDynamicTools=True, allowProviderModelFallback=False, dynamicTools=specs)
        if thread["isolatedDynamicTools"] is not True or thread.get("instructionSources") or thread["modelProvider"] != "openai" \
                or thread["reasoningEffort"] != s["effort"]:
            raise Ended("the conversation is not set up as asked")
        self.emit(type="system", subtype="init", model=thread["model"], tools=[spec["name"] for spec in specs],
                  mcp_servers=[dict(name="lab")], skills=[], slash_commands=[], plugins=[], additional_directories=[],
                  apiKeySource="none" if account.get("type") == "chatgpt" else str(account.get("type")),
                  effort=thread["reasoningEffort"], address_known=bool(self.email))
        self.limits(quota["rateLimits"])
        if account.get("type") != "chatgpt" or quota.get("ordinaryUsageAllowed") is False \
                or self.full():
            raise Ended("usage limit: the subscription cannot be used")
        self.thread = thread["thread"]["id"]

    def begin(self, prompt):
        s, ask = self.settings, lambda *args, **params: request(self.proc, self.retry, *args, **params)
        self.turn = ask(5, "turn/start", threadId=self.thread, effort=s["effort"], input=[dict(type="text", text=prompt)])["turn"]["id"]

    def follow(self):
        for line in self.proc.stdout:
            event = json.loads(line)
            method, params = event.get("method"), event.get("params") or {}
            if params.get("threadId", self.thread) != self.thread or (params.get("turnId") or self.turn) != self.turn:
                raise Ended("another conversation appeared")
            if method == "item/tool/call":
                out = self.tools.handle("tools/call", dict(name=params["tool"], arguments=params["arguments"]))
                text = "".join(part["text"] for part in out["content"])
                self.emit(type="tool", name=params["tool"], arguments=params["arguments"], result=text)
                send(self.proc, id=event["id"], result=dict(success=not out.get("isError"), contentItems=[dict(type="inputText", text=text)]))
            elif "id" in event:
                raise Ended(f"unexpected request of the client: {method}")
            elif method == "thread/tokenUsage/updated":
                total = params["tokenUsage"]["total"]
                usage, self.previous = usage_delta(total, self.previous), total
                if usage["totalTokens"]:
                    self.response("end_turn", dict(input_tokens=usage["input"], cache_read_input_tokens=usage["cacheRead"],
                                                   cache_creation_input_tokens=usage["cacheWrite"], output_tokens=usage["output"]))
            elif method == "account/rateLimits/updated":
                self.limits(params["rateLimits"])
            elif method == "model/rerouted":  # The runner ends this process when it reads the event.
                self.emit(type="system", subtype="model_refusal_fallback", fallback_model=params["toModel"], reason=params["reason"])
                raise Ended("the provider changed the model")
            elif method == "thread/compacted":
                self.emit(type="system", subtype="compact_boundary")
            elif method == "item/completed":
                self.emit(type="codex", item=params["item"])
                if params["item"]["type"] == "agentMessage":
                    self.text = params["item"]["text"]
            elif method == "error":
                if not params.get("willRetry"):
                    self.fail(params["error"])
                info = params["error"].get("codexErrorInfo")
                self.emit(type="system", subtype="api_retry", error="rate limit" if info in LIMITS else str(info))
            elif method == "turn/completed":
                if params["turn"]["status"] != "completed":
                    self.fail(params["turn"].get("error") or {})
                return
        raise Ended("the client ended")

    def result(self, error):
        total = {name: self.previous.get(name, 0) for name in ("inputTokens", "cachedInputTokens", "outputTokens")}
        self.emit(type="result", subtype="success", is_error=bool(error), result=error or self.text, num_turns=self.count,
                  modelUsage={self.model: total} if self.count else {}, address_seen=self.seen if self.email else None,
                  usage=dict(input_tokens=total["inputTokens"] - total["cachedInputTokens"],
                             cache_read_input_tokens=total["cachedInputTokens"], output_tokens=total["outputTokens"]))


def blank(command, own, env):
    """Create the client's database against an empty home. Otherwise a new one first imports all the user's old
    conversations, which takes minutes and has no place here."""
    (own / "blank").mkdir(exist_ok=True)
    with subprocess.Popen(command, cwd=own, env=env | dict(CODEX_HOME=str(own / "blank")),
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        request(proc, dict(provider_retry=dict(max_retries=0), provider_retries=[]), 1, "initialize",
                clientInfo=dict(name="aig_lab", version="1"))
        proc.stdin.close()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()


def main(conversation=Conversation):
    s, prompt, out = json.loads(sys.argv[1]), sys.stdin.read(), Path(sys.argv[2])
    (out / "circuits").mkdir(exist_ok=True)
    tools = Tools(Client(s["socket"], patience=60), s["task"], s["tools"], s["hold_seconds"], out, s["case"], s["chunk"],
                  s["tail_process_seconds"])
    own = Path(s["folder"])  # The user's settings must not reach the conversation, nor its state the user's folders.
    own.mkdir(parents=True, exist_ok=True)
    options = dict(model_reasoning_effort=s["effort"], model_auto_compact_token_limit=s["auto_compact_tokens"],
                   sqlite_home=str(own), web_search="disabled", forced_login_method="chatgpt")
    command = ["codex", "app-server", "--stdio", "--log-dir", str(own)]
    for feature in ("apps", "plugins", "hooks", "guardian_approval"):  # The last would let another model review tool calls.
        command += ["--disable", feature]
    for name, value in options.items():
        command += ["-c", f"{name}={json.dumps(value)}"]
    env = {name: value for name, value in os.environ.items() if name != "PYTHONPATH"}
    blank(command, own, env)
    for attempt in range(s["max_retries"] + 1):
        ready, error = False, None
        with subprocess.Popen(command, cwd=own, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
            run = conversation(s, tools, proc)
            try:
                run.start()
                ready = True
                run.begin(prompt)
                run.follow()
            except Exception as problem:
                error = str(problem) if isinstance(problem, Ended) else repr(problem)
            # When many clients start at once, reading the account may time out. The model has seen nothing yet.
            again = not ready and error.startswith("RuntimeError") and attempt < s["max_retries"]
            if not again:
                run.result(error)
            proc.stdin.close()  # The client leaves when its input ends.
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()
        if not again:
            break
        print(f"start {attempt + 1}: {error}", file=sys.stderr, flush=True)
        time.sleep(min(30, 2 ** attempt))
    sys.exit(bool(error))


if __name__ == "__main__":
    main()

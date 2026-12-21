"""Codex CLI stdio client. Only the lab bridge can execute a tool."""

import json
import os
from pathlib import Path
import subprocess
import time

from harness.common import dump


def tools(env):
    descriptions = json.loads(env["AIG_TOOLS"])
    fields = json.loads(env["AIG_FIELDS"])
    if fields:
        descriptions["delegate"] = env["AIG_DELEGATE"]
    specs = {}
    for name, description in descriptions.items():
        args = fields if name == "delegate" else ["code"]
        schema = dict(type="object", properties={k: {"type": "string"} for k in args},
                      required=args[:1], additionalProperties=False)
        specs[name] = dict(type="function", name=name, description=description, inputSchema=schema)
    return specs


def invoke(params, specs, env, cleanup):
    name, args = params["tool"], params["arguments"]
    if params.get("namespace") or name not in specs:
        raise RuntimeError("unexpected Codex tool")
    schema = specs[name]["inputSchema"]
    if (not isinstance(args, dict) or set(args) - schema["properties"].keys()
            or not set(schema["required"]) <= args.keys() or not all(isinstance(v, str) for v in args.values())):
        return dict(success=False, contentItems=[dict(type="inputText", text="Invalid tool arguments")])
    payload = json.dumps(dict(name=name, arguments=args)).encode()
    # Keep nested calls in the enclosing delegate session so its teardown reaps them too.
    root = env["AIG_CHILD"] == "0"
    with subprocess.Popen([env["AIG_PYTHON"], env["AIG_BRIDGE"]], env=env, start_new_session=root,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as bridge:
        try:
            data, _ = bridge.communicate(payload)
        except BaseException:
            if root:
                cleanup(bridge.pid)
            else:
                bridge.kill()
            raise
    if bridge.returncode or (Path(env["AIG_OUT"]) / "infra_error").exists():
        raise RuntimeError("Codex bridge failed")
    return dict(success=True, contentItems=[dict(type="inputText", text=data.decode())])


def usage_delta(total, previous):
    """The CLI includes cached input and reasoning in inputTokens and outputTokens."""
    required = {"inputTokens", "cachedInputTokens", "outputTokens", "reasoningOutputTokens", "totalTokens"}
    if not required <= total.keys():
        raise RuntimeError("missing Codex token counters")

    def delta(key):
        return total.get(key, 0) - previous.get(key, 0)

    read, write = delta("cachedInputTokens"), delta("cacheWriteInputTokens")
    usage = dict(input=delta("inputTokens") - read - write, cacheRead=read, cacheWrite=write,
                 output=delta("outputTokens"), reasoning=delta("reasoningOutputTokens"),
                 totalTokens=delta("totalTokens"))
    if (any(type(v) is not int or v < 0 for v in usage.values()) or usage["reasoning"] > usage["output"]
            or usage["totalTokens"] != delta("inputTokens") + usage["output"]):
        raise RuntimeError("inconsistent Codex token counters")
    return usage


def send(proc, **msg):
    proc.stdin.write(json.dumps(msg).encode() + b"\n")
    proc.stdin.flush()


def retry(report, params):
    attempt = report.get("retrying", 0) + 1
    if params.get("willRetry") is not True or attempt > report["provider_retry"]["max_retries"]:
        raise RuntimeError("Codex provider failure")
    report["retrying"] = attempt
    report["provider_retries"].append(dict(event="start", time=time.time(), attempt=attempt))


def recovered(report):
    if report.pop("retrying", None):
        report["provider_retries"].append(dict(event="end", time=time.time(), success=True))


def request(proc, report, seq, method, **params):
    send(proc, id=seq, method=method, params=params)
    for line in proc.stdout:
        msg = json.loads(line)
        if "id" in msg:
            if "method" in msg:
                raise RuntimeError("unexpected Codex server request during startup")
            if msg["id"] != seq or "result" not in msg:
                raise RuntimeError(f"Codex {method} failed")
            # The turn acknowledgement is not proof of a model response.
            if method != "turn/start":
                recovered(report)
            return msg["result"]
        if msg.get("method") == "error":
            retry(report, msg["params"])
        elif msg.get("method") == "model/rerouted":
            raise RuntimeError("Codex changed model")
    raise RuntimeError("Codex disconnected")


def solve(proc, cfg, prompt, report, state, env, cleanup):
    spec = cfg["model"]
    specs = tools(env)
    request(proc, report, 1, "initialize", clientInfo=dict(name="aig_lab", version="1"),
            capabilities=dict(experimentalApi=True))
    send(proc, method="initialized")
    account = request(proc, report, 2, "account/read", refreshToken=False).get("account")
    if not account or account["type"] != "chatgpt" or spec["billing_effective"] != "subscription":
        raise RuntimeError("Codex requires a ChatGPT subscription")
    thread = request(proc, report, 3, "thread/start", model=spec["model"], ephemeral=True, environments=[],
                     baseInstructions=cfg.get("research_system", ""), developerInstructions="", isolatedDynamicTools=True,
                     allowProviderModelFallback=False, dynamicTools=list(specs.values()))
    if (thread["isolatedDynamicTools"] is not True or thread.get("instructionSources")
            or thread["model"] != spec["model"] or thread["modelProvider"] != spec["provider"]
            or thread["reasoningEffort"] != spec["effort"]):
        raise RuntimeError("Codex thread configuration mismatch")
    report.update(auth=account["type"], isolated_dynamic_tools=True, tools=list(specs),
                  model=thread["model"], effort=thread["reasoningEffort"])
    if "research_system" in cfg:
        report["interface"] = dict(system=cfg["research_system"], tools=specs,
                                   sources=thread.get("instructionSources"), provider=thread["modelProvider"])
        report["compactions"] = []
    dump(state, report)
    tid = thread["thread"]["id"]
    turn = request(proc, report, 4, "turn/start", threadId=tid, effort=spec["effort"],
                   input=[dict(type="text", text=prompt)])
    turn_id = turn["turn"]["id"]
    previous = {}
    for line in proc.stdout:
        event = json.loads(line)
        method, params = event.get("method"), event.get("params", {})
        if params.get("threadId", tid) != tid or params.get("turnId", turn_id) != turn_id:
            raise RuntimeError("unexpected Codex thread or turn")
        if "id" in event and method != "item/tool/call":
            raise RuntimeError("unexpected Codex server request")
        if method == "item/tool/call":
            send(proc, id=event["id"], result=invoke(params, specs, env, cleanup))
        elif method == "thread/tokenUsage/updated":
            total = params["tokenUsage"]["total"]
            usage = usage_delta(total, previous)
            previous = total
            if not usage["totalTokens"]:
                continue
            report["messages"].append(dict(time=time.time(), model=spec["model"], usage=usage))
            recovered(report)
        elif method == "thread/compacted" and "interface" in report:
            report["compactions"].append(time.time())
        elif method == "item/completed":
            item = params["item"]
            if item["type"] == "agentMessage":
                report["text"] = item["text"]
        elif method == "error":
            retry(report, params)
        elif method == "model/rerouted":
            raise RuntimeError("Codex changed model")
        elif method == "turn/completed":
            if (params["turn"]["id"] != turn_id or params["turn"]["status"] != "completed"
                    or not report["messages"] or report.get("retrying")):
                raise RuntimeError("incomplete Codex turn")
            report["finish"] = "stop"
            return
        else:
            continue
        dump(state, report)
    raise RuntimeError("Codex disconnected during turn")


def run(cfg, prompt, report, state, cwd, env, child, cleanup):
    model = cfg["model"]
    cmd = ["codex", "app-server", "--stdio", "--log-dir", str(cwd),
           "--disable", "apps", "--disable", "plugins", "--disable", "hooks",
           "-c", "model_reasoning_effort=" + json.dumps(model["effort"])]
    # Keep API credentials out of both processes. The bridge gets the Docker endpoint
    # and config directory from the run record, not from inherited Docker variables.
    client_env = {k: os.environ[k] for k in ("HOME", "PATH", "CODEX_HOME", "LANG", "USER") if k in os.environ}
    with subprocess.Popen(cmd, cwd=cwd, env=client_env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, start_new_session=not child) as proc:
        try:
            solve(proc, cfg, prompt, report, state, {**client_env, **env}, cleanup)
            proc.communicate()
            report["returncode"] = proc.returncode
            if proc.returncode:
                raise RuntimeError("Codex CLI failed")
        finally:
            if child:
                proc.kill()
            else:
                cleanup(proc.pid)

"""Trusted model CLIs. Each invocation uses a new working directory and conversation."""

from contextlib import suppress
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

from bench import run
from harness.common import dump


HERE = Path(__file__).resolve().parent


def tool_names(cfg, child):
    names = ["run_python", "submit"]
    if not child and cfg["children"]:
        names.append("delegate")
    return names


def tools_env(cfg, out, child):
    slots = 0 if child else cfg["children"]
    fields = ["task" if i == 1 else f"task{i}" for i in range(1, slots + 1)]
    description = "Delegate task to one same-model helper. "
    if slots == 2:
        description += "Supply task2 to run two helpers in parallel. "
    elif slots > 2:
        description += f"Supply task2 through task{slots} to run helpers in parallel. "
    description += "Shared time and work directory, no nested delegation."
    return {
        "AIG_PYTHON": sys.executable, "AIG_BRIDGE": str(HERE / "bridge.py"),
        "AIG_OUT": str(out), "AIG_CHILD": str(int(child)),
        "AIG_FIELDS": json.dumps(fields), "AIG_DELEGATE": description,
    }


def command(cfg, out, child=False):
    spec = cfg["model"]
    model, effort = spec["model"], spec["effort"]
    if any("fable" in name.lower() for name in [model, *spec["allowed_responses"]]):
        raise ValueError("disallowed model")
    if spec["adapter"] == "claude":
        mcp = {"mcpServers": {"lab": {
            "type": "stdio", "command": sys.executable, "args": [str(HERE / "mcp.py")],
            "env": tools_env(cfg, out, child),
        }}}
        return [
            "claude", "-p", "--restricted", "--permission-mode", "dontAsk", "--model", model,
            "--effort", effort, "--setting-sources", "project", "--strict-mcp-config",
            "--mcp-config", json.dumps(mcp), "--disable-slash-commands", "--no-session-persistence",
            "--tools", "", "--allowedTools", ",".join("mcp__lab__" + t for t in tool_names(cfg, child)),
            "--output-format", "stream-json", "--verbose",
        ]
    if spec["adapter"] != "pi":
        raise ValueError("unknown adapter")
    return [
        "pi", "-p", "--provider", spec["provider"], "--model", model, "--thinking", effort,
        "--no-session", "--no-builtin-tools", "--no-mcp", "--no-extensions", "-e", str(HERE / "pi.ts"),
        "--no-skills", "--no-context-files", "--no-prompt-templates", "--no-themes",
        "--no-approve", "--mode", "json",
    ]


def capture(obj, cfg, report):
    spec = cfg["model"]
    allowed = spec["allowed_responses"]
    names = tool_names(cfg, report["child"])
    kind = obj["type"]
    if spec["adapter"] == "claude":
        if kind == "system" and obj.get("subtype") == "init":
            report.update(model=obj["model"], tools=obj["tools"], effort=obj.get("effort"),
                          mcp=obj.get("mcp_servers"))
            if obj["model"] != spec["model"] or set(obj["tools"]) != {"mcp__lab__" + t for t in names}:
                raise RuntimeError("unexpected model or tools")
        elif kind == "assistant":
            msg = obj["message"]
            if msg["model"] != "<synthetic>" and msg["model"] not in allowed:
                raise RuntimeError("unexpected assistant")
            report["messages"].append(dict(time=time.time(), id=msg.get("id"), usage=msg.get("usage"),
                                           model=msg["model"]))
            for part in msg.get("content", []):
                if part["type"] == "text":
                    report["text"] = part["text"]
        elif kind == "result":
            report.update(text=obj.get("result") or report.get("text", ""), usage=obj.get("usage"),
                          duration_api_ms=obj.get("duration_api_ms"),
                          modelUsage=obj.get("modelUsage", {}), finish=obj.get("subtype"),
                          is_error=obj.get("is_error"), denials=len(obj.get("permission_denials", [])))
            if set(report["modelUsage"]) - set(allowed):
                raise RuntimeError("unexpected model usage")
        elif kind == "rate_limit_event":
            limit = obj.get("rate_limit_info", {})
            keys = ("status", "rateLimitType", "utilization", "isUsingOverage")
            report.setdefault("limits", []).append({k: limit[k] for k in keys if k in limit})
    elif kind == "message_end" and obj["message"].get("role") == "assistant":
        msg = obj["message"]
        served = msg.get("responseModel") or msg["model"]
        if msg["model"] != spec["model"] or served not in allowed:
            raise RuntimeError("unexpected served model")
        report.update(model=msg["model"], effort=msg.get("thinkingLevel"), finish=msg["stopReason"])
        report["messages"].append(dict(time=time.time(), usage=msg.get("usage"), model=served,
                                       timestamp=msg.get("timestamp"), durationMs=msg.get("durationMs"),
                                       stop=msg["stopReason"], responseModel=msg.get("responseModel"),
                                       providerThinkingLevel=msg.get("providerThinkingLevel"),
                                       thinkingLevel=msg.get("thinkingLevel")))
        report["text"] = "".join(c["text"] for c in msg.get("content", []) if c["type"] == "text")
        if msg.get("errorMessage"):
            report["error"] = msg["errorMessage"][:350]
    elif kind == "tool_execution_start" and obj["toolName"] not in names:
        raise RuntimeError("unexpected tool")
    elif kind == "message_update" and obj.get("usage"):
        report["latest_stream_usage"] = obj["usage"]
    if report.get("effort") and report["effort"] != spec["effort"]:
        raise RuntimeError("unexpected effort")


def stop_session(sid):
    # The root CLI owns a fresh session. Kill the dispatchers first so they cannot
    # start another helper while we collect the remaining groups in this session.
    with suppress(ProcessLookupError):
        os.killpg(sid, signal.SIGKILL)
    for name in os.listdir("/proc"):
        if not name.isdecimal():
            continue
        with suppress(ProcessLookupError, PermissionError):
            pid = int(name)
            group = os.getpgid(pid)
            if group != sid and os.getsid(pid) == sid:
                os.killpg(group, signal.SIGKILL)


def harness(out, prompt, deadline, child=False):
    cfg = json.loads((out / "config.json").read_bytes())
    path = Path(tempfile.mkdtemp(dir=out, prefix="child-")) if child else out / "root"
    path.mkdir(exist_ok=True)
    env = dict(os.environ, CLAUDE_CODE_DISABLE_AUTO_MEMORY="1", CLAUDE_CODE_DISABLE_TERMINAL_TITLE="1",
               **tools_env(cfg, out, child))
    env.pop("ANTHROPIC_API_KEY", None)
    (path / "prompt.txt").write_text(prompt)
    report = dict(start=time.time(), key=cfg["key"], messages=[], child=child,
                  requested_effort=cfg["model"]["effort"])
    state = path / "metrics.json"
    dump(state, report)

    def alarm(*args):
        raise TimeoutError()

    previous = signal.signal(signal.SIGALRM, alarm)
    try:
        run.remaining(deadline)
        with tempfile.TemporaryDirectory(dir=out.parent.parent) as cwd, (path / "stderr").open("wb") as log:
            with subprocess.Popen(command(cfg, out, child), cwd=cwd, env=env, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=log, start_new_session=not child) as proc:
                try:
                    signal.setitimer(signal.ITIMER_REAL, run.remaining(deadline))
                    proc.stdin.write(prompt.encode())
                    proc.stdin.close()
                    for raw in proc.stdout:
                        if (out / "infra_error").exists():
                            raise RuntimeError("tool infrastructure error")
                        if raw.strip():
                            obj = json.loads(raw)
                            capture(obj, cfg, report)
                            if obj["type"] not in ("message_update", "stream_event"):
                                dump(state, report)
                    report["returncode"] = proc.wait()
                    if proc.returncode or report.get("is_error") or report.get("error"):
                        raise RuntimeError("model client failed")
                    if cfg["model"]["adapter"] == "pi":
                        marker = b"AIG_TOOLS="
                        tools = [json.loads(line[len(marker):])
                                 for line in (path / "stderr").read_bytes().splitlines() if line.startswith(marker)]
                        if not tools or any(set(names) != set(tool_names(cfg, child)) for names in tools):
                            raise RuntimeError("unexpected active tools")
                        report["tools"] = tools[-1]
                    if not report.get("model") or not report["messages"]:
                        raise RuntimeError("missing model evidence")
                finally:
                    signal.setitimer(signal.ITIMER_REAL, 0)
                    if child:
                        proc.kill()
                    else:
                        stop_session(proc.pid)
    except (TimeoutError, subprocess.TimeoutExpired):
        report["timeout"] = True
    except Exception as error:
        report["failure"] = str(error)[:250]
        with (out / "infra_error").open("a") as log:
            print(report["failure"], file=log)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
        report["end"] = time.time()
        dump(state, report)
    return report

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
from harness import codex, cpu_host
from harness.common import delegation_text, dump


HERE = Path(__file__).resolve().parent
# pi reads these from its agent directory. They are linked, never copied, so credentials stay
# where they are and token refreshes write through to the original file.
PI_AGENT_FILES = ("auth.json", "models.json")
# Transport settings carried over from the operator's pi settings; everything else is replaced.
PI_CARRIED_SETTINGS = ("transport", "httpIdleTimeoutMs")
# pi treats a Codex "Request blocked." as final; harness/pi.ts marks it retryable with this suffix.
PI_RETRY_MARK = " [aig-lab: provider temporarily unavailable]"
# Environment the harness sets for the Claude CLI, recorded in each call's metrics.
CLAUDE_CLIENT_ENV = ("CLAUDE_CODE_MAX_RETRIES", "CLAUDE_CODE_AUTO_COMPACT_WINDOW")

# Init fields that show what outside context the Claude CLI loaded; skills, slash commands and
# non-builtin plugins must be absent.
ISOLATION_FIELDS = ("skills", "slash_commands", "plugins", "agents", "additional_directories")


def tool_names(cfg, child):
    names = ["run_python"] if cfg.get("role") == "outer" else ["run_python", "submit"]
    if not child and cfg["children"]:
        names.append("delegate")
    return names


def tools_env(cfg, out, child):
    env = cfg["environment"]
    slots = 0 if child else cfg["children"]
    fields = ["task" if i == 1 else f"task{i}" for i in range(1, slots + 1)]
    adapter = cfg["model"]["adapter"]
    interface = "codex" if cfg.get("role") in ("inner", "outer") else "pi" if adapter == "pi" else "claude"
    return {
        "AIG_PYTHON": sys.executable, "AIG_BRIDGE": str(HERE / "bridge.py"),
        "AIG_OUT": str(out), "AIG_CHILD": str(int(child)),
        "AIG_FIELDS": json.dumps(fields), "AIG_DELEGATE": delegation_text(env, "delegate_tool", slots),
        "AIG_TOOLS": json.dumps(env["tools"][interface]),
    }


def uses_api(spec):
    return spec.get("billing_effective") == "api"


def command(cfg, out, child=False):
    spec = cfg["model"]
    model, effort = spec["model"], spec["effort"]
    # API billing: the CLI asks this helper for the key, so the key never appears in arguments or files.
    api = ["--settings", json.dumps({"apiKeyHelper": f"printenv {spec['api']['key_env']}"})] if uses_api(spec) else []
    if any("fable" in name.lower() for name in [model, *spec["allowed_responses"]]):
        raise ValueError("disallowed model")
    if spec["adapter"] == "claude":
        mcp = {"mcpServers": {"lab": {
            "type": "stdio", "command": sys.executable, "args": [str(HERE / "mcp.py")],
            "env": tools_env(cfg, out, child),
        }}}
        return [
            "claude", "-p", "--restricted", "--permission-mode", "dontAsk", "--model", model,
            "--effort", effort, "--setting-sources", "project", *api, "--strict-mcp-config",
            "--mcp-config", json.dumps(mcp), "--disable-slash-commands", "--no-session-persistence",
            "--tools", "", "--allowedTools", ",".join("mcp__lab__" + t for t in tool_names(cfg, child)),
            "--output-format", "stream-json", "--verbose",
        ]
    if spec["adapter"] != "pi":
        raise ValueError("unknown adapter")
    return [
        "pi", "-p", "--provider", spec["api"]["provider"] if uses_api(spec) else spec["provider"],
        "--model", model, "--thinking", effort,
        "--no-session", "--no-builtin-tools", "--no-mcp", "--no-extensions", "-e", str(HERE / "pi.ts"),
        "--no-skills", "--no-context-files", "--no-prompt-templates", "--no-themes",
        "--no-approve", "--mode", "json",
    ]


def pi_agent_dir(cfg, dest, source=None):
    """Fill dest with run-specific pi settings and links to the files pi needs; return the settings."""
    source = Path(source or os.environ.get("PI_CODING_AGENT_DIR") or Path.home() / ".pi/agent")
    policy = cfg["provider_retry"]
    base = read_json(source / "settings.json")
    provider = {k: v for k, v in base.get("retry", {}).get("provider", {}).items() if k == "timeoutMs"}
    settings = {k: base[k] for k in PI_CARRIED_SETTINGS if k in base}
    compact = auto_compact(cfg.get("auto_compact_tokens"), cfg["model"])
    if compact and compact["override"]:
        # pi compacts once context tokens exceed contextWindow - reserveTokens.
        settings["compaction"] = dict(enabled=True, reserveTokens=compact["context_window"] - compact["limit"])
    # Provider-level retries are invisible in the event stream, so every retry is an agent retry.
    settings["retry"] = dict(enabled=True, maxRetries=policy["max_retries"],
                             baseDelayMs=policy["base_delay_ms"], provider=dict(provider, maxRetries=0))
    for name in PI_AGENT_FILES:
        if name == "auth.json" and uses_api(cfg["model"]):
            # pi runs this command when it needs the key, so the key is not written to the agent directory.
            api = cfg["model"]["api"]
            (dest / name).write_text(json.dumps({api["provider"]: dict(
                type="api_key", key=f"!printenv {api['key_env']}")}) + "\n")
        elif (source / name).exists():
            (dest / name).symlink_to(source / name)
    (dest / "settings.json").write_text(json.dumps(settings, indent=2) + "\n")
    return settings


def auto_compact(limit, spec):
    """Where the client compacts: the configured limit, or the model's own window when that is smaller."""
    if limit is None:
        return None
    window = spec["context_window"]
    return dict(limit=min(limit, window), context_window=window, override=limit < window)


def read_json(path):
    return json.loads(path.read_bytes()) if path.exists() else {}


def capture(obj, cfg, report):
    spec = cfg["model"]
    allowed = spec["allowed_responses"]
    names = tool_names(cfg, report["child"])
    kind = obj["type"]
    if spec["adapter"] == "claude":
        if kind == "system" and obj.get("subtype") == "init":
            report.update(model=obj["model"], tools=obj["tools"], effort=obj.get("effort"),
                          mcp=obj.get("mcp_servers"), api_key_source=obj.get("apiKeySource"),
                          isolation={k: obj.get(k) for k in ISOLATION_FIELDS})
            if obj["model"] != spec["model"] or set(obj["tools"]) != {"mcp__lab__" + t for t in names}:
                raise RuntimeError(f"unexpected model or tools: {obj['model']!r} {sorted(obj['tools'])!r}")
            expected = "apiKeyHelper" if uses_api(spec) else "none"
            if obj.get("apiKeySource") != expected:
                raise RuntimeError(f"unexpected API key source: {obj.get('apiKeySource')!r}, expected {expected!r}")
            plugins = obj.get("plugins")
            if (obj.get("skills") != [] or obj.get("slash_commands") != [] or type(plugins) is not list
                    or any(not isinstance(p, dict) or p.get("path") != "builtin"
                           or not isinstance(p.get("source"), str) or not p["source"].endswith("@builtin")
                           for p in plugins)):
                raise RuntimeError(f"outside context loaded: skills {obj.get('skills')!r} slash commands "
                                   f"{obj.get('slash_commands')!r} plugins {plugins!r}")
        elif kind == "assistant":
            msg = obj["message"]
            if report.pop("retrying", None):
                report["provider_retries"].append(dict(time=time.time(), event="end", success=True))
            if msg["model"] != "<synthetic>" and msg["model"] not in allowed:
                raise RuntimeError(f"unexpected assistant: {msg['model']!r}")
            report["messages"].append(dict(time=time.time(), id=msg.get("id"), usage=msg.get("usage"),
                                           model=msg["model"]))
            for part in msg.get("content", []):
                if part["type"] == "text":
                    report["text"] = part["text"]
        elif kind == "result":
            if report.pop("retrying", None):
                report["provider_retries"].append(dict(time=time.time(), event="end",
                                                       success=not obj.get("is_error")))
            report.update(text=obj.get("result") or report.get("text", ""), usage=obj.get("usage"),
                          duration_api_ms=obj.get("duration_api_ms"),
                          modelUsage=obj.get("modelUsage", {}), finish=obj.get("subtype"),
                          is_error=obj.get("is_error"), denials=len(obj.get("permission_denials", [])))
            if set(report["modelUsage"]) - set(allowed):
                raise RuntimeError(f"unexpected model usage: {sorted(set(report['modelUsage']) - set(allowed))!r}")
        elif kind == "system" and obj.get("subtype") == "api_retry":
            # The CLI retries the request itself. The next assistant message ends the retry;
            # a retry that runs out ends in an error result.
            report["retrying"] = True
            report["provider_retries"].append(dict(
                time=time.time(), event="start", attempt=obj.get("attempt"),
                max_attempts=obj.get("max_retries"), delay_ms=obj.get("retry_delay_ms"),
                error=f"{obj.get('error_status')} {obj.get('error')}"[:350]))
        elif kind == "rate_limit_event":
            limit = obj.get("rate_limit_info", {})
            keys = ("status", "rateLimitType", "utilization", "isUsingOverage")
            report.setdefault("limits", []).append({k: limit[k] for k in keys if k in limit})
    elif kind == "message_end" and obj["message"].get("role") == "assistant":
        msg = obj["message"]
        served = msg.get("responseModel") or msg["model"]
        if msg["model"] != spec["model"] or served not in allowed:
            raise RuntimeError(f"unexpected served model: {msg['model']!r} {served!r}")
        report.update(model=msg["model"], effort=msg.get("thinkingLevel"), finish=msg["stopReason"])
        report["messages"].append(dict(time=time.time(), usage=msg.get("usage"), model=served,
                                       timestamp=msg.get("timestamp"), durationMs=msg.get("durationMs"),
                                       stop=msg["stopReason"], responseModel=msg.get("responseModel"),
                                       providerThinkingLevel=msg.get("providerThinkingLevel"),
                                       thinkingLevel=msg.get("thinkingLevel")))
        report["text"] = "".join(c["text"] for c in msg.get("content", []) if c["type"] == "text")
        if msg.get("errorMessage"):
            report["error"] = msg["errorMessage"].removesuffix(PI_RETRY_MARK)[:350]
    elif kind == "auto_retry_start":
        # pi retries the failed request in the same session; the error it retries is the last one.
        report["retrying"] = report.get("error")
        report["provider_retries"].append(dict(
            time=time.time(), event="start", attempt=obj["attempt"], max_attempts=obj["maxAttempts"],
            delay_ms=obj["delayMs"], error=obj["errorMessage"].removesuffix(PI_RETRY_MARK)[:350]))
    elif kind == "auto_retry_end":
        report["provider_retries"].append(dict(
            time=time.time(), event="end", attempt=obj["attempt"], success=obj["success"],
            error=(obj.get("finalError") or "").removesuffix(PI_RETRY_MARK)[:350] or None))
        retried = report.pop("retrying", None)
        # Only the error that started this retry is cleared, and only once the request succeeded.
        if obj["success"] and retried is not None and report.get("error") == retried:
            del report["error"]
    elif kind == "tool_execution_start" and obj["toolName"] not in names:
        raise RuntimeError(f"unexpected tool: {obj['toolName']!r}")
    elif kind == "message_update" and obj.get("usage"):
        report["latest_stream_usage"] = obj["usage"]
    if report.get("effort") and report["effort"] != spec["effort"]:
        raise RuntimeError(f"unexpected effort: {report['effort']!r}")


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
    bridge_env = tools_env(cfg, out, child)
    env = dict(os.environ, CLAUDE_CODE_DISABLE_AUTO_MEMORY="1", CLAUDE_CODE_DISABLE_TERMINAL_TITLE="1",
               CLAUDE_CODE_MAX_RETRIES=str(cfg["provider_retry"]["max_retries"]),
               **bridge_env)
    for name in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_AUTO_COMPACT_WINDOW", "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE",
                 "DISABLE_AUTO_COMPACT", "DISABLE_COMPACT"):
        env.pop(name, None)
    (path / "prompt.txt").write_text(prompt)
    report = dict(start=time.time(), key=cfg["key"], messages=[], child=child,
                  requested_effort=cfg["model"]["effort"], provider_retry=cfg["provider_retry"],
                  provider_retries=[])
    state = path / "metrics.json"
    dump(state, report)

    def alarm(*args):
        raise TimeoutError()

    previous = signal.signal(signal.SIGALRM, alarm)
    try:
        run.remaining(deadline)
        with tempfile.TemporaryDirectory(dir=out.parent.parent) as cwd, \
                tempfile.TemporaryDirectory(dir=out.parent.parent, prefix="pi-agent-") as agent, \
                (path / "stderr").open("wb") as log:
            if cfg["model"]["adapter"] == "codex":
                try:
                    signal.setitimer(signal.ITIMER_REAL, run.remaining(deadline))
                    codex.run(cfg, prompt, report, state, cwd, bridge_env, child, stop_session)
                    return report
                finally:
                    signal.setitimer(signal.ITIMER_REAL, 0)
            if cfg["model"]["adapter"] == "pi":
                report["pi_settings"] = pi_agent_dir(cfg, Path(agent))
                env["PI_CODING_AGENT_DIR"] = agent
            else:
                compact = auto_compact(cfg.get("auto_compact_tokens"), cfg["model"])
                if compact and compact["override"]:
                    # The CLI compacts once the context reaches this many tokens.
                    env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = str(compact["limit"])
                report["client_env"] = {k: env[k] for k in CLAUDE_CLIENT_ENV if k in env}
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
    except cpu_host.MemoryPressure:
        raise  # A pressure interruption is handled by the driver.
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

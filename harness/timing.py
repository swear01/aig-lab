"""Measure settled response and tool durations without changing solver budgets."""

import math

from harness.common import read


def number(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def total(values, incomplete):
    known = [v for v in values if number(v)]
    if not known:
        return None, "unknown"
    return sum(known), "lower_bound" if incomplete or len(known) < len(values) else "complete"


def union_seconds(intervals, start, end):
    covered = 0
    cursor = start
    for left, right in sorted(intervals):
        right = min(right, end)
        covered += max(0, right - max(left, cursor))
        cursor = max(cursor, right)
    return covered


def summarize(out, run, adapter):
    """Totals include every helper. The wall partition counts delegated work inside delegate."""
    start = run["start"]
    elapsed = run["elapsed"]
    end = start + elapsed
    by_tool = dict(run_python=0.0, submit=0.0, delegate=0.0)
    intervals = []
    for call in run["calls"] + run["interrupted_calls"]:
        left, right = call["start"], call.get("end", end)
        by_tool[call["tool"]] += max(0, min(end, right) - max(start, left))
        intervals.append((left, right))
    tools = union_seconds(intervals, start, end)

    durations, reasoning = [], []
    served, responses, efforts = set(), set(), set()
    incomplete = False
    for directory in [out / "root", *sorted(p for p in out.glob("child-*") if p.is_dir())]:
        path = directory / "metrics.json"
        agent = read(path) if path.exists() else {}
        messages = agent.get("messages", [])
        served.update(m["model"] for m in messages if m.get("model") not in (None, "<synthetic>"))
        unfinished = (not agent.get("end") or agent.get("returncode") != 0
                      or bool(agent.get("failure") or agent.get("is_error")))
        incomplete |= unfinished
        if adapter == "claude":
            # Claude reports one aggregate; iterating its assistant chunks would double count.
            times = [agent.get("duration_api_ms")]
            details = (agent.get("usage") or {}).get("output_tokens_details") or {}
            reasoning.append(details.get("thinking_tokens"))
            served.update(agent.get("modelUsage") or {})
        else:
            reasoning.extend([(m.get("usage") or {}).get("reasoning") for m in messages] or [None])
            if adapter == "pi":
                times = [m.get("durationMs") for m in messages] or [None]
                responses.update(m["responseModel"] for m in messages if m.get("responseModel"))
                efforts.update(m["providerThinkingLevel"] for m in messages if m.get("providerThinkingLevel"))
            else:
                # Codex usage deltas lack per-request timing and provider effort.
                times = [None]
        durations.extend(times)
        if directory == out / "root":
            root_ms, root_status = total(times, unfinished)
            root_messages = messages

    model_ms, model_status = total(durations, incomplete)
    tokens, token_status = total(reasoning, incomplete)
    # Pi supplies request intervals. Claude's aggregate cannot expose overlap with tools.
    model_wall = other = None
    basis = "unknown"
    if root_status == "complete":
        if adapter == "pi" and all(number(m.get("timestamp")) and number(m.get("durationMs"))
                                   for m in root_messages):
            requests = [(m["timestamp"] / 1000, (m["timestamp"] + m["durationMs"]) / 1000)
                        for m in root_messages]
            model_wall = max(0.0, union_seconds(intervals + requests, start, end) - tools)
            basis = "request_intervals"
        elif root_ms / 1000 + tools <= elapsed:
            model_wall = root_ms / 1000
            basis = "root_aggregate_estimate"
        if model_wall is not None:
            other = max(0, elapsed - tools - model_wall)
    timing = dict(model_wait_seconds=model_ms / 1000 if model_ms is not None else None,
                  model_wait_status=model_status, tool_seconds=by_tool,
                  tool_total_seconds=sum(by_tool.values()), interrupted_tools=len(run["interrupted_calls"]),
                  wall_seconds=dict(model_wait=model_wall, tools=tools, harness_other=other),
                  wall_basis=basis)
    inference = dict(served_models=sorted(served | responses), response_models=sorted(responses),
                     provider_efforts=sorted(efforts),
                     reasoning_tokens=tokens, reasoning_status=token_status)
    return dict(timing=timing, inference=inference)

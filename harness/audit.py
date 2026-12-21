"""Independently replay a frozen development batch and export private usage reports."""

import argparse
from collections import Counter
import csv
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import tempfile

from bench import loop, resources, run
from bench.verify import truth_rows, verify
from harness import adapters, cpu_host, slots, timing
from harness.common import ROOT, VERSIONS, TASK, assignments, environment_file, label as run_label, public_text, read, render_prompt, submission_policy, task_statement


def check(condition, message):
    if not condition:
        raise ValueError(message)


def verify_hash(root, name, expected):
    path = root / name
    check(path.resolve().is_relative_to(root.resolve()), "artifact outside archive")
    run.require_file(path)
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            h.update(block)
    check(h.hexdigest() == expected, f"hash mismatch for {name}")


def count_tokens(agent, adapter):
    """Count settled usage only. Streaming updates overlap final messages."""
    if adapter == "claude":
        events = [agent.get("usage")]
        fields = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
    else:
        events = [m.get("usage") for m in agent["messages"]]
        fields = ("input", "cacheWrite", "cacheRead", "output")
    counts = Counter()
    partial = bool(not agent.get("end") or agent.get("returncode") != 0 or agent.get("is_error"))
    reasoning = 0
    for event in events:
        if not event or any(event.get(field) is None for field in fields):
            partial = True
            continue
        values = [event[field] for field in fields]
        if adapter in ("pi", "codex"):
            check(sum(values) == event["totalTokens"], f"{adapter.capitalize()} usage mismatch")
            thought = event.get("reasoning")
        else:
            thought = (event.get("output_tokens_details") or {}).get("thinking_tokens")
        check(all(type(n) is int and n >= 0 for n in values + [thought] if n is not None),
              "invalid token count")
        reasoning = None if thought is None or reasoning is None else reasoning + thought
        counts.update(dict(zip(("input", "cache_write", "cache_read", "output"), values)))
        counts["total"] += sum(values)
    if not counts["total"]:
        return {}, True
    return dict(counts, reasoning=reasoning), bool(partial)


def audit_agents(folder, alias, model, child_limit, stop, *, role=None):
    agents = {}
    intervals = []
    responses, served, levels = set(), set(), set()
    usage = Counter()
    partial = False
    children = sorted(p for p in folder.glob("child-*") if p.is_dir())
    for directory in [folder / "root", *children]:
        path = directory / "metrics.json"
        agent = read(path)
        child = path.parent.name != "root"
        check(agent["child"] == child and agent["key"] == alias, "unexpected agent role")
        check(agent["requested_effort"] == model["effort"], "wrong requested effort")
        if child:
            intervals.append((agent["start"], 1))
            if agent.get("end"):
                intervals.append((agent["end"], -1))
        else:
            normal = (agent.get("returncode") == 0 and not agent.get("failure")
                      and not agent.get("is_error") and agent.get("finish") in ("success", "stop"))
            expected = "timeout" if agent.get("timeout") else "auto" if normal else "error"
            check(stop == expected, "stop classification mismatch")
        if agent.get("effort"):
            check(agent["effort"] == model["effort"], "wrong effort")
        allowed = adapters.tool_names({"children": child_limit, "role": role}, child)
        if model["adapter"] == "claude" and agent.get("tools") is not None:
            check(set(agent["tools"]) == {"mcp__lab__" + name for name in allowed}, "unexpected tools")
        elif model["adapter"] == "pi":
            for line in (directory / "stderr").read_text(errors="replace").splitlines():
                if line.startswith("AIG_TOOLS="):
                    check(set(json.loads(line.split("=", 1)[1])) == set(allowed), "unexpected tools")
        elif model["adapter"] == "codex":
            if role:
                from harness.research_runtime import check_interface
                check_interface(folder, agent, role, child)
            check(agent.get("auth") == "chatgpt", "missing Codex subscription evidence")
            check(agent.get("isolated_dynamic_tools") is True and isinstance(agent.get("tools"), list)
                  and sorted(agent["tools"]) == sorted(allowed), "unexpected Codex tools")
            check(agent.get("model") == model["model"] and agent.get("effort") == model["effort"],
                  "wrong Codex thread model or effort")
            check(all(isinstance(m, dict) and m.get("model") == model["model"] for m in agent["messages"]),
                  "unexpected Codex model")
            if agent.get("returncode") == 0:
                check(agent.get("finish") == "stop" and agent["messages"], "missing Codex completion evidence")
        if agent.get("model"):
            check(agent["model"] == model["model"], "wrong requested model")
        responses.update(agent.get("modelUsage") or {})
        for message in agent["messages"]:
            if message.get("model") not in (None, "<synthetic>"):
                served.add(message["model"])
            if message.get("responseModel"):
                responses.add(message["responseModel"])
            if message.get("providerThinkingLevel"):
                levels.add(message["providerThinkingLevel"])
            if message.get("thinkingLevel"):
                check(message["thinkingLevel"] == model["effort"], "wrong thinking level")
        counts, incomplete = count_tokens(agent, model["adapter"])
        partial |= incomplete
        agents[path.parent.name] = counts
        usage.update({k: v for k, v in counts.items() if v is not None})
    for name in served | responses:
        check(name in model["allowed_responses"], "unexpected response model")
    active = peak = 0
    for _, delta in sorted(intervals):
        active += delta
        peak = max(peak, active)
    check(peak <= child_limit, "child concurrency exceeded")
    if any(count.get("reasoning") is None for count in agents.values()):
        usage.pop("reasoning", None)
    status = "unknown" if not usage else "lower_bound" if partial or stop != "auto" else "complete"
    return dict(agents=agents, peak_children=peak, token_status=status, **usage,
                served=sorted(served), response_models=sorted(responses), provider_effort=sorted(levels))


def replay_call(directory, event, truth, spec):
    check(event["id"] == directory.name and read(directory / "result.json") == event,
          "tool result differs from archive")
    for name, digest in event["artifacts"].items():
        verify_hash(directory, name, digest)
    status = event["status"]
    check(status != "infrastructure_error", "tool infrastructure failure")
    check(event["tool"] in {"submit", "run_python", "delegate"}, "unexpected tool")
    check(not (event["child"] and event["tool"] == "delegate"), "nested delegation")
    check(not (status == "passed" and event["tool"] != "submit"), "invalid tool success")
    if event["tool"] != "submit":
        return
    if "trimmed_lines" in event or "candidate.raw" in event["artifacts"] or (directory / "candidate.raw").exists():
        check({"candidate.raw", "candidate.aiger"} <= event["artifacts"].keys(), "missing normalization evidence")
        raw = run.read_file(directory / "candidate.raw", run.MAX_AIGER)
        canonical = loop.trim_aag_tail(raw)
        check(len(raw) > len(canonical) and run.digest(canonical) == event["artifacts"]["candidate.aiger"]
              and event.get("trimmed_lines") == raw.count(b"\n", len(canonical))
              and event.get("first_trimmed_line") == canonical.count(b"\n") + 1,
              "AAG normalization differs on replay")
    verdict = event.get("verdict")
    if not verdict:
        check(status not in {"passed", "not_equivalent", "over_depth"}, "missing verdict")
        return
    check("candidate.aiger" in event["artifacts"], "missing submitted candidate")
    if "undecided" in verdict:
        check(status == "undecided", "invalid undecided record")
        return
    data = run.read_file(directory / "candidate.aiger", run.MAX_AIGER)
    try:
        result = verify(data, truth, dimensions=run.dimensions(spec))
    except ValueError as error:
        result = {"error": str(error)}
    check(result == verdict, "candidate replay differs")
    if "error" in result:
        expected = "invalid_candidate"
    elif not result["equivalent"]:
        expected = "not_equivalent"
    elif result["depth"] > spec["depth"]:
        expected = "over_depth"
    else:
        expected = "passed"
    check(status in {expected, "timeout"}, "submission status disagrees with replay")


def replay(folder, record, truth):
    calls = record["calls"]
    archived = {p.parent.name for p in folder.glob("call-*/result.json")}
    check(len(archived) == len(calls) and archived == {e["id"] for e in calls}, "call index mismatch")
    passed = []
    outcomes = Counter()
    for event in calls:
        directory = folder / event["id"]
        check(not directory.is_symlink(), "invalid tool directory")
        replay_call(directory, event, truth, record["case"])
        outcomes[event["tool"] + "/" + event["status"]] += 1
        if event["status"] == "passed":
            elapsed = event["end"] - record["start"]
            check(0 <= elapsed <= record["timeout"], "late submission")
            passed.append(event)
    row = dict(passed=bool(passed), calls=len(calls), outcomes=outcomes, valid=len(passed))
    if not passed:
        check(not record.get("best") and not (folder / "candidate.aiger").exists(), "unearned best")
        return row
    first = min(passed, key=lambda e: e["end"])
    best = min(passed, key=lambda e: (e["verdict"]["ands"], e["verdict"]["depth"]))
    check(record["best"] == best, "wrong best candidate")
    check(record["artifacts"]["candidate.aiger"] == best["artifacts"]["candidate.aiger"],
          "archived candidate differs from best")
    return dict(row, ands=best["verdict"]["ands"], depth=best["verdict"]["depth"],
                first_ands=first["verdict"]["ands"], first_seconds=first["end"] - record["start"],
                best_seconds=best["end"] - record["start"])


def shared_usage(batch, record, profile):
    """Replay the lease timeline and verify the container's initial and final CPU limits."""
    policy = batch["scheduling"]
    check(record["scheduling_mode"] == policy["mode"] == "shared_compute", "wrong scheduling mode")
    idle = policy["idle_cpuset"]
    check(record["resources"]["cpuset"] == record["cpuset"] == idle, "wrong idle CPU slot")
    idle_profile = dict(profile, cpus=policy["idle_cpus"])
    slots.validate_cgroup(record["cgroup_start"], idle_profile, idle)
    leases = record["compute_leases"]
    check(isinstance(leases, list), "invalid lease list")
    wait = compute = previous = 0
    for lease in leases:
        queued, granted, released = lease["queued"], lease["granted"], lease["released"]
        start = released if granted is None else granted
        check(all(type(t) in (int, float) for t in (queued, start, released))
              and previous <= queued <= start <= released < math.inf, "invalid lease times")
        check(type(lease["background"]) is bool, "invalid background flag")
        if granted is None:
            check(lease["cpuset"] is None and not lease["background"], "invalid cancelled lease")
        else:
            check(lease["cpuset"] in batch["cpusets"], "unknown compute slot")
        wait += start - queued
        compute += released - start
        previous = released
    final = record["final_cpuset"]
    check(final == idle or (leases and final in batch["cpusets"] and final == leases[-1]["cpuset"]),
          "wrong final CPU slot")
    slots.validate_cgroup(record["cgroup"], idle_profile if final == idle else profile, final)
    cpu = (record["cgroup"]["usage_usec"] - record["cgroup_start"]["usage_usec"]) / 1_000_000
    totals = dict(queue_wait_seconds=wait, compute_seconds=compute, cpu_seconds=cpu)
    for name, seconds in totals.items():
        check(type(record[name]) in (int, float) and 0 <= record[name] < math.inf
              and math.isclose(record[name], seconds), f"invalid {name}")
    return dict(scheduling_mode=policy["mode"], **totals)


def check_infrastructure(folder, batch, record, alias):
    model = batch["models"][alias]
    if "submission_policy" in record:
        check(record["submission_policy"] == submission_policy(batch), "submission policy mismatch")
    check(record["infrastructure_errors"] == [], f"infra errors: {record['infrastructure_errors']}")
    check(not (folder / "infra_error").exists(), "infrastructure failure marker")
    check(record["stop_class"] in {"auto", "timeout"}, "harness failure")
    check(record["model"] == model["model"] and record["requested_effort"] == model["effort"],
          "model or effort mismatch")
    check(record["timeout"] == batch["duration"] and record["max_parallel_children"] == batch["children"],
          "run limits differ from batch")
    check(record["provider_retry"] == batch["provider_retry"], "provider retry policy differs from batch")
    identity = batch["identity"]
    check(record["versions"]["image_id"] == identity["daemon_id"] in batch["image"]["daemon_ids"]
          and record["identity"] == identity and all(identity[k] == batch["image"][k]
          for k in ("config_digest", "layers")), "wrong frozen image")
    check(record["host"] == batch["host"] and record["cpu_model"] == batch["cpu_model"], "wrong host")
    gpu = record["gpu_sampling"]
    cpu = batch["gpu"] == "none"
    if cpu:
        check(record["mode"] == "cpu" and record["gpu"] == "none" and gpu is None
              and batch["gpu_status"] is None, "unexpected GPU on CPU-only host")
        check(run.digest(batch["host"].encode()) == batch["cpu_layout"]["host_sha256"], "wrong CPU-only host")
        check(record["host_guard"] == batch["host_guard"], "CPU host policy mismatch")
        cpu_host.check_run(record, batch["host_guard"])
    else:
        check(record["mode"] == "gpu" and record["gpu"] == batch["gpu"]
              and gpu["count"] == len(gpu["samples"]) > 0 and "error" not in gpu, "missing or failed GPU measurement")
    check(record["cpu_interference"]["capacity_seconds"] > 0, "missing CPU measurement")
    verify_hash(folder.parent, "batch.json", record["batch_sha256"])
    limits = record["resources"]
    profile, raw = resources.load(run.ROOT / batch["resources"])
    check(profile == limits["profile"] and run.digest(raw) == limits["sha256"], "resource profile drift")
    scheduling = {}
    if cpu:
        cpu_host.validate(batch, profile)
        layout = batch["cpu_layout"]
        slot = limits["cpuset"]
        expected = "P" if slot == layout["p_cpus"] else "E"
        check(slot == record["cpuset"] and record["slot_type"] == expected
              and slot in [layout["p_cpus"], *layout["e_cpus"]], "CPU slot type mismatch")
        scheduling = dict(slot_type=expected, memory_mib=profile["memory_mib"],
                          host_min_available_mib=record["host_min_available_mib"])
    if "scheduling" in batch:
        scheduling = shared_usage(batch, record, profile)
    else:
        check(record.get("scheduling_mode", "dedicated") == "dedicated", "wrong scheduling mode")
        check(limits["cpuset"] in batch["cpusets"], "wrong CPU slot")
        for key in ("cgroup_start", "cgroup"):
            slots.validate_cgroup(record[key], profile, limits["cpuset"])
    check(record["memory_events"] == slots.memory_events(record["cgroup_start"], record["cgroup"]),
          "memory events differ from cgroup measurements")
    if "smoke" in batch:
        billing = record["billing"]
        check(billing["requested"] == model.get("billing"), "billing policy mismatch")
        if billing["effective"] == "api":
            check(model.get("billing") == "api" and billing["organization"] == model["api"]["expected_org"],
                  "wrong billing organization")
        else:
            check(billing["effective"] == "subscription" and
                  (model.get("billing") != "api" or billing.get("fallback")), "unexpected billing fallback")
        check(record["snapshot_ok"], "missing workspace snapshot")
    return scheduling


def audit_run(folder, batch, case, truth, alias):
    model = batch["models"][alias]
    record = read(folder / "run.json")
    scheduling = check_infrastructure(folder, batch, record, alias)
    if "research" in batch:
        reg = batch["research"]
        check(record["research"] == {k: reg[k] for k in ("snapshot", "split", "repeat", "fixed")}
              and read(folder / "config.json")["research_system"] == reg["system"]
              and record["batch_sha256"] == run.digest((folder.parent / "batch.json").read_bytes()),
              "wrong research snapshot or fixed interface")
    gpu = record["gpu_sampling"]
    check(case["id"] == record["case_name"] and case["case"] == record["case"], "wrong task")
    check(case["case"]["depth"] == batch["depth"], "wrong depth target")
    check(run.digest(truth) == record["truth_sha256"] == case["truth_sha256"], "truth mismatch")
    truth_rows(truth, *run.dimensions(case["case"]))
    for name, digest in record["artifacts"].items():
        verify_hash(folder, name, digest)
    if record["snapshot_ok"]:
        check("workspace.tar.gz" in record["artifacts"], "missing workspace snapshot hash")
    check(record["version"] == batch["version"], "wrong research version")
    check(record["environment_sha256"] == run.digest(json.dumps(batch["environment"], sort_keys=True,
                                                                ensure_ascii=False).encode()),
          "environment differs from batch")
    check(record["task_sha256"] == run.digest(task_statement(batch["task_text"], batch["duration"],
                                                             public_text(folder / "task")).encode()),
          "task statement differs from batch")
    prompt = (folder / "public.txt").read_bytes()
    check(prompt == (folder / "root/prompt.txt").read_bytes(), "prompt mismatch")
    # The model saw exactly the frozen version: prompt, tool texts and helper prompt.
    check(prompt == render_prompt(batch["environment"], batch["task_text"], batch["duration"], batch["children"],
                                  public_text(folder / "task")).encode(), "prompt differs from the version files")
    check(read(folder / "config.json")["environment"] == batch["environment"], "tool environment differs from batch")
    for name in run.PUBLIC_FILES:
        key = "task/" + name
        check(case["artifacts"][key] == record["artifacts"][key], "public task hash mismatch")
        check((folder / key).read_bytes() in prompt, "missing public task")
    check(not any(marker.encode() in prompt for marker in [str(folder.parent), *batch["order"]]),
          "private prompt marker")
    replayed = replay(folder, record, truth)
    measured = timing.summarize(folder, record, model["adapter"])
    check(all(record[k] == v for k, v in measured.items()), "timing or inference differs from archive")
    return dict(seconds=record["elapsed"], stop=record["stop_class"], cgroup=record["cgroup"],
                submission_policy=submission_policy(batch),
                host=record["host"], cpu_model=record["cpu_model"], mode=record["mode"],
                cpu_interference=record["cpu_interference"],
                gpu_sampling=None if gpu is None else dict({k: v for k, v in gpu.items() if k != "samples"},
                                  slowest_query_seconds=max((q["seconds"] for s in gpu["samples"] for q in s.get("queries", [])
                                                             if "seconds" in q), default=None)),
                snapshot_ok=record["snapshot_ok"], prompt_sha256=run.digest(prompt),
                task_sha256=record["task_sha256"], version=record["version"],
                **audit_agents(folder, alias, model, batch["children"], record["stop_class"], role=batch.get("role")),
                **replayed, **measured, **scheduling)


def retry_counts(folder):
    """Count provider retries for any run with a record, including rejected ones."""
    try:
        retries = read(folder / "run.json")["provider_retries"] or []
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    ends = [r for r in retries if r["event"] == "end"]
    # A request whose retries never ended (the run stopped mid-retry) did not succeed. Each client
    # retries on its own and driver.collect concatenates them, so track the pending one per client.
    pending = {}
    for r in retries:
        pending[r.get("client")] = r["event"] == "start"
    open_requests = sum(pending.values())
    return dict(provider_retry_attempts=sum(r["event"] == "start" for r in retries),
                provider_retry_recovered=sum(bool(r["success"]) for r in ends),
                provider_retry_exhausted=sum(not r["success"] for r in ends) + open_requests)


def memory_counts(folder):
    """Container memory events, peak processes and exhausted calls for any run with a record. Model results."""
    counts = {}
    try:
        counts["memory_exhausted_calls"] = sum(bool(read(path).get("memory_exhausted"))
                                               for path in folder.glob("call-*/result.json"))
        record = read(folder / "run.json")
        counts.update({"memory_" + key: record["memory_events"][key] for key in slots.MEMORY_EVENTS})
        counts["pids_peak"] = record["cgroup"]["pids.peak"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass  # A run that failed before its final cgroup read lists what it has.
    return counts


def smoke_evidence(row):
    """A model can time out or fail to solve, but we must observe actual tool execution."""
    check(row["served"], "smoke lacks a confirmed model response")
    check(row["snapshot_ok"], "smoke workspace was not archived")
    executed = {"run_python/executed", "submit/passed", "submit/over_depth", "submit/not_equivalent"}
    # A call that ran out of memory did execute, and exhaustion is a model result.
    check(any(row["outcomes"].get(k) for k in executed) or row.get("memory_exhausted_calls"),
          "smoke lacks a completed tool execution")


def resume_history(out, batch):
    """Resumes of this batch, checked against the batch record and the run dirs they set aside."""
    path = out / "resume.json"
    history = read(path) if path.exists() else []
    labels = {run_label(batch, alias, case) for case in batch["order"] for alias in batch["models"]}
    aside = set()
    for entry in history:
        check(entry["batch_sha256"] == run.digest((out / "batch.json").read_bytes()),
              "resume record belongs to another batch")
        for item in entry["rerun"]:
            name = item["aside"].removeprefix("aside/")
            check(item["label"] in labels and Path(name).name == name
                  and name.startswith(item["label"] + ".") and (out / "aside" / name).is_dir(),
                  "set-aside run is missing or invalid")
            aside.add(name)
    check({p.name for p in (out / "aside").glob("*")} <= aside, "set-aside run without a resume record")
    return history


def audit(out, truth_dir):
    batch = read(out / "batch.json")
    if "predecessor" in batch:
        prior = batch["predecessor"]
        check(Path(prior["batch"]).name == prior["batch"] and prior["batch"] != "..", "invalid predecessor")
        previous = out.parent / prior["batch"]
        verify_hash(previous, "batch.json", prior["batch_sha256"])
        labels = {run_label(batch, k, c) for k in batch["models"] for c in batch["order"]}
        check(bool(prior["completed"]) and prior["completed"].keys() < labels, "invalid predecessor coverage")
        for name, digest in prior["completed"].items():
            verify_hash(previous, f"{name}/run.json", digest)
            check(not (previous / name / "infra_error").exists(), "invalidated predecessor result")
    if "subscription_stop_percent" in batch or "host_guard" in batch:
        progress = read(out / "progress.json")
        check(not any(progress.get(key) for key in ("awaiting_quota_review", "active", "pending", "halted"))
              and set(progress["done"]) == set(assignments(batch)),
              "cannot audit incomplete Codex or CPU batch")
    check(batch["models"] and batch["order"] and batch["source"], "empty batch")
    for name, digest in batch["source"].items():
        verify_hash(run.ROOT, name, digest)
    if "research" in batch:
        from harness.research_runtime import check_inner
        check_inner(out, batch)
    else:
        version = ROOT / VERSIONS / batch["version"]
        check(batch["environment"] == read(environment_file(batch)) and batch["image"] == read(version / "image.json")
              and batch["task_text"] == read(ROOT / TASK), "batch copy differs from the version files")
    verify_hash(out, "cases.jsonl", batch["cases_sha256"])
    cases = [json.loads(line) for line in (out / "cases.jsonl").read_text().splitlines()]
    check([entry["id"] for entry in cases] == batch["order"], "case list mismatch")
    resume_history(out, batch)
    check(len({entry["truth_sha256"] for entry in cases}) == len(cases), "duplicate truth")
    rows = []
    for case in cases:
        case_id = case["id"]
        check(case_id and Path(case_id).name == case_id, "invalid case ID")
        truth = run.read_file(truth_dir / (case_id + ".truth"), run.MAX_TRUTH)
        prompts = set()
        for alias, model in batch["models"].items():
            label = run_label(batch, alias, case_id)
            if label in batch.get("predecessor", {}).get("completed", {}):
                check(not (out / label).exists(), "duplicate previous CPU run")
                continue
            check(Path(label).name == label, "invalid run label")
            row = dict(label=label, case=case_id, model=model["model"], effort=model["effort"],
                       **retry_counts(out / label), **memory_counts(out / label))
            try:
                row.update(audit_run(out / label, batch, case, truth, alias))
                if batch.get("mode") == "smoke":
                    smoke_evidence(row)
                prompts.add(row["prompt_sha256"])
                check(len(prompts) == 1, "inconsistent prompt across models")
                row["state"] = "verified"
            except (KeyError, ValueError, OSError, TypeError, RuntimeError) as error:
                row.update(state="invalid", error=str(error))
            rows.append(row)
    return rows


def csv_value(value):
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def aside_rows(out, history):
    """Retry and memory counts of set-aside runs. They are not scored, but what happened in them stays listed."""
    batch = read(out / "batch.json")
    runs = {run_label(batch, alias, case): (model["model"], case)
            for case in batch["order"] for alias, model in batch["models"].items()}
    # An interrupted resume records the same move twice.
    moved = {item["aside"]: item["label"] for entry in history for item in entry["rerun"]}
    pressure = {item["aside"] for entry in history if entry.get("kind") == "memory_pressure"
                for item in entry["rerun"]}
    return [dict(model=runs[name][0], case=f"{runs[name][1]}（{aside}）",
                 **retry_counts(out / aside), **({} if aside in pressure else memory_counts(out / aside)))
            for aside, name in moved.items()]


def export(out, rows):
    history = read(out / "resume.json") if (out / "resume.json").exists() else []
    every = rows + aside_rows(out, history) if history else rows
    summary = dict(planned=len(rows), verified=sum(r["state"] == "verified" for r in rows),
                   passed=sum(r["state"] == "verified" and r["passed"] for r in rows),
                   problems={r["label"]: r["error"] for r in rows if r["state"] != "verified"},
                   provider_retries={m: {k: sum(r.get("provider_retry_" + k, 0) for r in every if r["model"] == m)
                                         for k in ("recovered", "exhausted", "attempts")}
                                     for m in dict.fromkeys(r["model"] for r in every)},
                   memory_runs=[{k: r.get(k, "—") for k in ("model", "case", "pids_peak", "memory_oom", "memory_oom_kill",
                                                    "memory_max", "memory_exhausted_calls")}
                                for r in every if r.get("memory_exhausted_calls")
                                or any(r.get("memory_" + k) for k in slots.MEMORY_EVENTS)],
                   memory_event_runs={m: sum(any(r.get("memory_" + k) for k in slots.MEMORY_EVENTS)
                                             for r in every if r["model"] == m)
                                      for m in dict.fromkeys(r["model"] for r in every)})
    lines = [
        f"# {read(out / 'batch.json')['version'].upper()} 開發紀錄",
        "",
        f"已核對 {summary['verified']} / {summary['planned']} 組，達標 {summary['passed']} 組。",
        "",
        "供應端請求重試（含未通過稽核的組；不計入模型結果，用盡者已列為基礎設施錯誤）：",
        "",
        "| 模型 | 重試成功的請求 | 重試用盡的請求 | 重試次數 |",
        "|---|---:|---:|---:|",
        *(f"| {m} | {n['recovered']} | {n['exhausted']} | {n['attempts']} |"
          for m, n in summary["provider_retries"].items()),
        "",
        "容器記憶體事件（含未通過稽核的組；屬模型結果，不列為基礎設施錯誤）：",
        "",
        "| 模型 | 觸及記憶體上限的組數 |",
        "|---|---:|",
        *(f"| {m} | {n} |" for m, n in summary["memory_event_runs"].items()),
        "",
        "耗盡記憶體的組（模型、題目、程序數峰值、oom / oom_kill / max、標記 memory_exhausted 的呼叫數）：",
        "",
        "| 模型 | 題目 | 程序數峰值 | oom | oom_kill | max | 呼叫數 |",
        "|---|---|---:|---:|---:|---:|---:|",
        *(f"| {r['model']} | {r['case']} | {r['pids_peak']} | {r['memory_oom']} | {r['memory_oom_kill']} "
          f"| {r['memory_max']} | {r['memory_exhausted_calls']} |" for r in summary["memory_runs"]),
        "",
        "| 組別 | 稽核 | 停止 | AND | 深度 | 首解秒 | 總秒 | tokens | 用量完整性 | 主機負載峰值（1/5/15 分） |",
        "|---|---|---|---:|---:|---:|---:|---:|---|---|",
    ]
    for row in rows:
        cells = [row.get(k, "—") for k in ("label", "state", "stop", "ands", "depth", "first_seconds",
                                           "seconds", "total", "token_status")]
        peak = (row.get("gpu_sampling") or {}).get("peak_load_average")
        cells.append("/".join(f"{v:.1f}" for v in peak) if peak else "—")
        lines.append("| " + " | ".join(str(round(v, 3) if isinstance(v, float) else v) for v in cells) + " |")
    lines.extend(f"\n- {label}　{why}" for label, why in summary["problems"].items())
    if history:
        summary["resumes"] = history
        summary["memory_pressure_retries"] = [item for entry in history if entry.get("kind") == "memory_pressure"
                                              for item in entry["rerun"]]
        if summary["memory_pressure_retries"]:
            lines.append(f"主機記憶體壓力造成 {len(summary['memory_pressure_retries'])} 次基礎設施中斷，另列重跑。")
        lines.extend(["", "續跑紀錄（移開的組保留在 `aside/`，不計分）：", ""])
        for entry in summary["resumes"]:
            when = datetime.fromtimestamp(entry["time"], timezone.utc).isoformat(timespec="seconds")
            lines.append(f"- {when}　沿用 {len(entry['completed'])} 組，重跑 {len(entry['rerun'])} 組，"
                         f"首次派發 {len(entry['unstarted'])} 組")
            lines.extend(f"  - {item['label']}　{' '.join(item['reason'].split())}" for item in entry["rerun"])
    report = "\n".join(lines) + "\n"
    for filename, data in (("summary.md", report), ("summary.json", summary),
                           ("usage.json", rows), ("usage.csv", None)):
        with tempfile.NamedTemporaryFile(dir=out, mode="w", encoding="utf-8", delete=False) as stream:
            if filename.endswith(".csv"):
                writer = csv.DictWriter(stream, fieldnames=list(dict.fromkeys(k for r in rows for k in r)))
                writer.writeheader()
                writer.writerows({k: csv_value(v) for k, v in r.items()} for r in rows)
            elif filename.endswith(".json"):
                json.dump(data, stream, ensure_ascii=False, indent=2)
            else:
                stream.write(data)
        Path(stream.name).replace(out / filename)
    print(report)
    return int(bool(summary["problems"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--truth-dir", type=Path, required=True)
    args = parser.parse_args()
    return export(args.out, audit(args.out, args.truth_dir))


if __name__ == "__main__":
    raise SystemExit(main())

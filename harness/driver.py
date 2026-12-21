"""One isolated solver run. Launched in a fresh process by harness.batch."""

from contextlib import ExitStack, nullcontext
import hashlib
from pathlib import Path
import json
import subprocess
import sys
import time

from bench import resources, run
from harness import adapters, billing, cpu_host, flash_capacity, flash_compute, slots, timing, metrics as monitoring
from harness.common import ROOT, dump, fingerprint, label, public_text, read, render_prompt, task_statement

# PID 1 must reap orphaned solver processes, including background tool jobs.
IDLE = """import signal
signal.signal(signal.SIGCHLD, signal.SIG_IGN)
signal.signal(signal.SIGINT, signal.SIG_IGN)
signal.pause()
"""


def prompt_for(batch, task):
    return render_prompt(batch["environment"], batch["task_text"], batch["duration"], batch["children"],
                         public_text(task))


def collect(out, report):
    calls = [read(path) for path in sorted(out.glob("call-*/result.json"))]
    report["calls"] = calls
    report["interrupted_calls"] = [read(path) for path in sorted(out.glob("call-*/started.json"))
                                   if not (path.parent / "result.json").exists()]
    if report["interrupted_calls"] and report.get("stop_class") != "timeout" and not report.get("pressure_retry"):
        report["infrastructure_errors"].append("tool terminated without a result")
    errors = report["infrastructure_errors"]
    errors.extend(c["id"] for c in calls if c["status"] == "infrastructure_error")
    if (out / "infra_error").exists() and not errors:
        errors.append((out / "infra_error").read_text()[:500])
    valid = [c for c in calls if c["status"] == "passed"]
    if valid:
        best = min(valid, key=lambda c: (c["verdict"]["ands"], c["verdict"]["depth"]))
        report["best"] = best
        data = run.read_file(out / best["id"] / "candidate.aiger", run.MAX_AIGER)
        run.save(out, "candidate.aiger", data, report)


def archive(out, report, docker, name, deadline):
    # No further submissions are accepted. Never extract this untrusted archive on the host.
    path = out / "workspace.tar.gz"
    with path.open("xb") as stream:
        subprocess.run([*docker, "exec", name, "python3", "-I", "-B", "-c",
                        (ROOT / "harness/snapshot.py").read_text()],
                       stdout=stream, stderr=subprocess.PIPE, timeout=run.remaining(deadline), check=True)
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    report["artifacts"][path.name] = digest.hexdigest()
    report["snapshot_ok"] = True


def monitored(out, batch, report, docker, name, profile, cpuset, prompt, deadline, start, compute=None, pressure=None):
    """Run the model, then return its metrics and the archive deadline, counted after sampling has stopped."""
    monitored_cores = ",".join(batch["cpusets"]) if compute else cpuset
    query_seconds = None if batch["gpu"] == "none" else batch["gpu_query_seconds"]
    interval = batch["host_guard"]["overcommit"]["sample_seconds"] if pressure else batch["sample_seconds"]
    with monitoring.monitor(report, profile, monitored_cores, interval, query_seconds,
                            out.parent / "progress.json", pressure):
        with compute.serving(name, out, deadline) if compute else nullcontext() as endpoint:
            if compute:
                dump(out / "config.json", dict(read(out / "config.json"), compute_socket=endpoint))
            metrics = adapters.harness(out, prompt, deadline)
            report["elapsed"] = time.monotonic() - start
        measure_deadline = time.monotonic() + batch["archive_seconds"]
        if compute:
            cpuset = compute.current
            if cpuset == compute.idle:
                profile = compute.idle_profile
        report["cgroup"] = slots.measure(docker, name, measure_deadline, profile, cpuset)
        report["memory_events"] = slots.memory_events(report["cgroup_start"], report["cgroup"])
        if compute:
            report["cpu_seconds"] = (report["cgroup"]["usage_usec"] - report["cgroup_start"]["usage_usec"]) / 1e6
    if "host_guard" in batch:
        cpu_host.check_run(report, batch["host_guard"])
    return metrics, time.monotonic() + batch["archive_seconds"]


def solve(out, batch, key, case, cpuset, truth, report, endpoint=None):
    root = out.parent
    if (fingerprint(ROOT / batch["config"], batch) != batch["source"]
            or run.digest((root / "cases.jsonl").read_bytes()) != batch["cases_sha256"]
            or read(root / "checks.json")["batch"] != report["batch_sha256"]):
        raise ValueError("frozen source or batch mismatch")
    expected = next(r for r in map(json.loads, (root / "cases.jsonl").read_text().splitlines())
                    if r["id"] == case)
    spec = run.stage_task(root / "cases" / case / "task", out, report)
    if (expected["artifacts"] != report["artifacts"] or spec["depth"] != batch["depth"]
            or expected["truth_sha256"] != run.digest(run.read_file(truth, run.MAX_TRUTH))):
        raise ValueError("frozen task mismatch")
    report["truth_sha256"] = expected["truth_sha256"]
    image = batch["identity"]["daemon_id"]
    docker, limits = run.local_docker(out, report, image, ROOT / batch["resources"], cpuset)
    if (report["versions"]["image_id"] != image
            or report["resources"]["sha256"] != batch["source"][batch["resources"]]):
        raise ValueError("frozen tool image or profile mismatch")
    profile = report["resources"]["profile"]
    prompt = prompt_for(batch, out / "task")
    run.save(out, "public.txt", prompt.encode(), report)
    report["task_sha256"] = run.digest(task_statement(batch["task_text"], batch["duration"],
                                                      public_text(out / "task")).encode())
    layout = {"cpu_layout": batch["cpu_layout"]} if batch["gpu"] == "none" else {}
    slots.check_topology(profile, batch["cpusets"] if "scheduling" in batch else [cpuset], **layout)
    with ExitStack() as stack:
        compute = None
        if "scheduling" in batch:
            if not endpoint or cpuset != batch["scheduling"]["idle_cpuset"]:
                raise RuntimeError("missing Flash pool or incorrect idle slot")
            report["available_mib"] = flash_capacity.check_memory(batch["scheduling"], profile)
            compute = flash_compute.Compute(batch, report, endpoint, docker, profile)
            stack.callback(compute.finish)
            limits = resources.docker_args(compute.idle_profile, cpuset)
            report["resources"]["docker_args"] = limits
        else:
            stack.enter_context(slots.reserve(profile, cpuset, **layout))
        policy = batch.get("host_guard", {}).get("overcommit")
        if layout:
            reserve = 0 if policy else profile["memory_mib"]
            report["host_min_available_mib"] = cpu_host.memory(batch["host_guard"], reserve)
            report["host_guard"] = batch["host_guard"]
            if policy and report["host_min_available_mib"] < policy["admit_mib"]:
                raise cpu_host.MemoryPressure("CPU host pressure during admission")
        if "research" in batch:
            from harness.research_runtime import neutralize
            neutralize(out, limits)
        start = time.monotonic()
        deadline = start + batch["duration"]
        report["start"] = time.time()
        dump(out / "start.json", report)
        with run.container(docker, image, deadline, IDLE, limits) as name:
            run.checked([*docker, "start", name], run.remaining(deadline))
            initial = compute.idle_profile if compute else profile
            report["cgroup_start"] = slots.measure(docker, name, deadline, initial, cpuset)
            extra = {}
            if "research" in batch:
                from harness.research_snapshot import stage
                reg = batch["research"]
                stage(docker, name, deadline, Path(reg["store"]), reg["snapshot"], reg["base"], reg["policy"])
                extra = dict(role=batch["role"], research_system=reg["system"])
                report["research"] = {k: reg[k] for k in ("snapshot", "split", "repeat", "fixed")}
            dump(out / "config.json", dict(deadline=deadline, key=key, **extra,
                 model=dict(batch["models"][key], billing_effective=report["billing"]["effective"]),
                 children=batch["children"], environment=batch["environment"],
                 provider_retry=batch["provider_retry"], auto_compact_tokens=batch.get("auto_compact_tokens"),
                 case=spec, truth=str(truth), docker=docker, name=name))
            pressure = cpu_host.pressure_probe(stack, batch, docker, name, deadline) if policy else None
            metrics, cleanup = monitored(out, batch, report, docker, name, profile, cpuset, prompt,
                                         deadline, start, compute, pressure)
            if metrics.get("timeout"):
                stop = "timeout"
            elif metrics.get("finish") in ("stop", "success") and not metrics.get("failure"):
                stop = "auto"
            else:
                stop = "error"
            report.update(stop_class=stop, stop=metrics.get("finish") or stop,
                          stop_reason=metrics.get("text", "")[-1500:])
            archive(out, report, docker, name, cleanup)


def execute(root, key, case, cpuset, truth_dir, endpoint=None):
    with slots.batch_lock(root, "workers", shared=True):
        return record_run(root, key, case, cpuset, truth_dir, endpoint)


def record_run(root, key, case, cpuset, truth_dir, endpoint=None):
    batch = read(root / "batch.json")
    model = batch["models"][key]
    out = root / label(batch, key, case)
    out.mkdir(mode=0o700)
    report = dict(model=model["model"], requested_effort=model["effort"], case_name=case,
                  timeout=batch["duration"], max_parallel_children=batch["children"],
                  provider_retry=batch["provider_retry"], version=batch["version"],
                  auto_compact=adapters.auto_compact(batch.get("auto_compact_tokens"), model),
                  environment_sha256=run.digest(json.dumps(batch["environment"], sort_keys=True,
                                                           ensure_ascii=False).encode()),
                  host=batch["host"], cpu_model=batch["cpu_model"], cpuset=cpuset,
                  mode="cpu" if batch["gpu"] == "none" else "gpu", gpu=batch["gpu"], identity=batch["identity"],
                  host_python=sys.executable, host_verifier_python=sys.version,
                  versions={}, artifacts={}, snapshot_ok=False, infrastructure_errors=[],
                  batch_sha256=run.digest((root / "batch.json").read_bytes()))
    if "submission_policy" in batch:
        report["submission_policy"] = batch["submission_policy"]
    if "scheduling" in batch:
        report.update(scheduling_mode=batch["scheduling"]["mode"], queue_wait_seconds=0, compute_seconds=0)
    try:
        if "round_policy" in batch:
            job = read(root / "assignment.json")
            if (job["commit"], job["host"], job["alias"], job["case"], job["cpuset"]) != (
                    batch["harness_commit"], batch["host"], key, case, cpuset):
                raise ValueError("run differs from assignment")
            report.update(round=job["round"], attempt=job["attempt"], harness_commit=job["commit"],
                          slot_type="E", memory_mib=read(ROOT / batch["resources"])["memory_mib"])
        if report["mode"] == "cpu":
            layout = batch["cpu_layout"]
            if cpuset not in [layout["p_cpus"], *layout["e_cpus"]]:
                raise ValueError("run outside CPU layout")
            report["slot_type"] = "P" if cpuset == layout["p_cpus"] else "E"
        report["billing"] = billing.choose(model)
        solve(out, batch, key, case, cpuset, truth_dir / (case + ".truth"), report, endpoint)
    except Exception as error:
        if isinstance(error, cpu_host.MemoryPressure):
            report["pressure_retry"] = True
        report["infrastructure_errors"].append(repr(error)[:500])
    if report.get("billing", {}).get("effective") == "api":
        try:
            relative = out.relative_to(root.parent.parent) if "round_policy" in batch else out.name
            usd, exhausted = billing.settle(out, model, report["billing"], f"{batch['id']}/{relative}")
            report["billing"]["estimated_usd"] = None if usd is None else round(usd, 6)
            if usd is None:
                report["infrastructure_errors"].append("billing: cost could not be estimated")
            if exhausted:
                report["infrastructure_errors"].append("API credit exhausted")
        except Exception as error:
            report["infrastructure_errors"].append(f"billing ledger: {error!r}"[:500])
    collect(out, report)
    if "elapsed" in report:
        try:
            report.update(timing.summarize(out, report, model["adapter"]))
        except Exception as error:
            report.update(timing=None, inference=None)
            report["infrastructure_errors"].append(f"timing: {error!r}"[:500])
    # Client retries of single provider requests: neither model results nor infrastructure errors.
    try:
        report["provider_retries"] = [
            dict(retry, client=path.parent.name)
            for path in sorted(out.glob("*/metrics.json")) for retry in read(path).get("provider_retries", [])]
    except Exception as error:
        report["provider_retries"] = None
        report["infrastructure_errors"].append(f"provider_retries: {error!r}"[:500])
    if report["infrastructure_errors"]:
        report["stop_class"] = "infrastructure_error"
    dump(out / "run.json", report)
    return report["stop_class"]

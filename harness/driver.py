"""One isolated solver run. Launched in a fresh process by harness.batch."""

import hashlib
import json
import subprocess
import time

from bench import run
from harness import adapters, slots, timing, metrics as monitoring
from harness.common import ROOT, dump, fingerprint, label, read

# PID 1 must reap orphaned solver processes, including background tool jobs.
IDLE = """import signal
signal.signal(signal.SIGCHLD, signal.SIG_IGN)
signal.signal(signal.SIGINT, signal.SIG_IGN)
signal.pause()
"""


def prompt_for(batch, task):
    seconds = batch["duration"]
    children = batch["children"]
    delegation = ""
    if children:
        delegation = "You may ask one helper via task"
        if children == 2:
            delegation += " or two in parallel via task and task2"
        elif children > 2:
            delegation += f" or up to {children} in parallel via task through task{children}"
        delegation = ("Use delegate only if useful. " + delegation +
                      ". Helpers share the same model, workspace and deadline. Use distinct file names.\n")
    public = "\n".join(n + ":\n" + (task / n).read_text() for n in run.PUBLIC_FILES)
    return f"""Synthesize the following combinational AIG. The wall-clock ceiling is {seconds} seconds, including reasoning, tools and verification. You decide when to finish. You may keep optimizing after a valid submission or end immediately when further work seems unlikely to help. There is no minimum runtime or required number of attempts. To stop, send your final short answer including the reason for stopping. You may also stop without a solution and explain why.
Use the provided tools. run_python executes Python 3 with standard library in a persistent, isolated /work directory. You can write, edit or replace any tools there. Import the public function with 'from function import f'. The three public files are in /task. Each call starts a new Python process. Files persist.
submit executes Python there and verifies the single ASCII (AAG) or binary (AIG) AIGER circuit printed to stdout. For binary use sys.stdout.buffer.write. Only graphs sent through submit count. Diagnostics belong on stderr. The verifier checks every input, returns counterexamples, and preserves the smallest passing graph. You may resubmit.
ASCII AIGER header: aag M I 0 O A. M is the largest variable index (I+A for dense IDs), I inputs, O outputs, A ANDs. Follow with I input literals, O output literals, and A triples (lhs rhs rhs), one per line. Input literals start at 2. Inversion toggles bit 0. Maximum 100000 ANDs, 8 MiB.
{batch["tool_info"]}
{delegation}""" + public


def collect(out, report):
    calls = [read(path) for path in sorted(out.glob("call-*/result.json"))]
    report["calls"] = calls
    report["interrupted_calls"] = [read(path) for path in sorted(out.glob("call-*/started.json"))
                                   if not (path.parent / "result.json").exists()]
    if report["interrupted_calls"] and report.get("stop_class") != "timeout":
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


def solve(out, batch, key, case, cpuset, truth, report):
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
    slots.check_topology(profile, [cpuset])
    with slots.reserve(profile, cpuset):
        start = time.monotonic()
        deadline = start + batch["duration"]
        report["start"] = time.time()
        dump(out / "start.json", report)
        with run.container(docker, image, deadline, IDLE, limits) as name:
            run.checked([*docker, "start", name], run.remaining(deadline))
            report["cgroup_start"] = slots.measure(docker, name, deadline, profile, cpuset)
            dump(out / "config.json", dict(deadline=deadline, key=key, model=batch["models"][key],
                 children=batch["children"], tool_info=batch["tool_info"],
                 provider_retry=batch["provider_retry"], smoke=batch["mode"] == "smoke", case=spec,
                 truth=str(truth), docker=docker, name=name))
            with monitoring.monitor(report, profile, cpuset, batch["sample_seconds"]):
                metrics = adapters.harness(out, prompt, deadline)
                report["elapsed"] = time.monotonic() - start
                cleanup = time.monotonic() + batch["archive_seconds"]
                report["cgroup"] = slots.measure(docker, name, cleanup, profile, cpuset)
                report["memory_events"] = slots.memory_events(report["cgroup_start"], report["cgroup"])
            if metrics.get("timeout"):
                stop = "timeout"
            elif metrics.get("finish") in ("stop", "success") and not metrics.get("failure"):
                stop = "auto"
            else:
                stop = "error"
            report.update(stop_class=stop, stop=metrics.get("finish") or stop,
                          stop_reason=metrics.get("text", "")[-1500:])
            archive(out, report, docker, name, cleanup)


def execute(root, key, case, cpuset, truth_dir):
    batch = read(root / "batch.json")
    model = batch["models"][key]
    out = root / label(batch, key, case)
    out.mkdir(mode=0o700)
    report = dict(model=model["model"], requested_effort=model["effort"], case_name=case,
                  timeout=batch["duration"], max_parallel_children=batch["children"],
                  provider_retry=batch["provider_retry"],
                  host=batch["host"], cpu_model=batch["cpu_model"], cpuset=cpuset,
                  mode="gpu", gpu=batch["gpu"], identity=batch["identity"],
                  versions={}, artifacts={}, snapshot_ok=False, infrastructure_errors=[],
                  batch_sha256=run.digest((root / "batch.json").read_bytes()))
    try:
        solve(out, batch, key, case, cpuset, truth_dir / (case + ".truth"), report)
    except Exception as error:
        report["infrastructure_errors"].append(repr(error)[:500])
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

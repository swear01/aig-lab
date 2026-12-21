"""One outer-loop session. Only the candidate directory can cross the version boundary."""

import os
from pathlib import Path
import sys
import time

from bench import run
from harness import audit as replay
from harness import billing, driver, preflight, research_snapshot, slots, timing
from harness.common import ROOT, dump, read


# Stop only the session's remaining processes inside this fresh PID namespace.
# A late fork invalidates collection rather than racing a writer during transfer.
_QUIESCE = r"""
import os, select, signal, sys
from pathlib import Path
if (os.readlink("/proc/self/ns/pid") == sys.argv[1]
        or sys.argv[2].encode() not in Path("/proc/1/cmdline").read_bytes().split(b"\0")):
    raise RuntimeError("unexpected PID namespace or init")

def workers():
    return {int(p) for p in os.listdir("/proc") if p.isdecimal()} - {1, os.getpid()}

exits = select.poll()
pending = set()
for pid in workers():
    try:
        fd = os.pidfd_open(pid)
        signal.pidfd_send_signal(fd, signal.SIGKILL)
    except ProcessLookupError:
        continue
    pending.add(fd)
    exits.register(fd, select.POLLIN)
while pending:
    for fd, _ in exits.poll():
        pending.remove(fd)
        exits.unregister(fd)
if workers():
    raise RuntimeError("unexpected background process after shutdown")
"""


def _quiesce(docker, name, deadline):
    run.checked([*docker, "exec", name, "python3", "-I", "-S", "-B", "-c", _QUIESCE,
                 os.readlink("/proc/self/ns/pid"), driver.IDLE], run.remaining(deadline))


def _contract(batch):
    alias, = batch["models"]
    model = batch["models"][alias]
    if (batch["role"] != "outer" or model["adapter"] != "codex" or model["billing"] != "subscription"
            or set(batch["environment"]["tools"]["codex"]) != {"run_python"}):
        raise ValueError("outer research requires an isolated subscription client without submit")
    return alias, model


def _session(out, batch, development, candidate, record):
    from harness.research_runtime import neutralize

    alias, model = _contract(batch)
    preflight.check_interpreter(batch)
    research = batch["research"]
    policy = research["policy"]
    if not research["development_sha256"]:
        raise ValueError("missing development authorization")
    image = batch["identity"]["daemon_id"]
    cpuset = record["cpuset"]
    docker, limits = run.local_docker(out, record, image, ROOT / batch["resources"], cpuset)
    if (record["versions"]["image_id"] != image
            or record["resources"]["sha256"] != batch["source"][batch["resources"]]):
        raise ValueError("outer image or resource profile changed")
    neutralize(out, limits)
    profile = record["resources"]["profile"]
    slots.check_topology(profile, [cpuset])
    prompt = batch["environment"]["prompt"]
    run.save(out, "public.txt", prompt.encode(), record)
    with slots.reserve(profile, cpuset):
        start = time.monotonic()
        deadline = start + batch["duration"]
        record["start"] = time.time()
        dump(out / "start.json", record)
        with run.container(docker, image, deadline, driver.IDLE, limits) as name:
            run.checked([*docker, "start", name], run.remaining(deadline))
            record["cgroup_start"] = slots.measure(docker, name, deadline, profile, cpuset)
            research_snapshot.stage(docker, name, deadline, Path(research["store"]), research["snapshot"],
                                    research["base"], policy, development,
                                    development_sha256=research["development_sha256"])
            dump(out / "config.json", dict(role=batch["role"], key=alias, deadline=deadline,
                 model=dict(model, billing_effective=record["billing"]["effective"]),
                 children=batch["children"], environment=batch["environment"],
                 research_system=research["system"], provider_retry=batch["provider_retry"],
                 auto_compact_tokens=batch.get("auto_compact_tokens"), docker=docker, name=name))
            metrics, cleanup = driver.monitored(out, batch, record, docker, name, profile, cpuset,
                                                prompt, deadline, start)
            record["stop_class"] = "timeout" if metrics.get("timeout") else "auto"
            if metrics.get("failure") or (not metrics.get("timeout") and metrics.get("finish") != "stop"):
                raise RuntimeError("outer model session failed")
            _quiesce(docker, name, cleanup)
            try:
                record["candidate_sha256"] = research_snapshot.capture(docker, name, cleanup, candidate, policy)
            except ValueError as error:
                # A rejected model artifact still consumed the scheduled research budget.
                record.update(candidate_sha256=None, delivery_error=str(error))
            driver.archive(out, record, docker, name, cleanup)


def execute(out, batch, development, candidate):
    """Run a quota-approved stage once. Keep failure evidence, never retry it here."""
    _, model = _contract(batch)
    cpuset, = batch["cpusets"]
    if batch != read(out.parent / "batch.json") or candidate.exists() or candidate.is_symlink():
        raise ValueError("outer batch changed or candidate already exists")
    out.mkdir(mode=0o700)
    record = dict(role=batch["role"], research=batch["research"], model=model["model"],
                  requested_effort=model["effort"], billing=billing.choose(model), timeout=batch["duration"],
                  max_parallel_children=batch["children"], provider_retry=batch["provider_retry"],
                  host=batch["host"], cpu_model=batch["cpu_model"], cpuset=cpuset, version=batch["version"],
                  mode="gpu", gpu=batch["gpu"], identity=batch["identity"], host_python=sys.executable,
                  versions={}, artifacts={}, snapshot_ok=False, infrastructure_errors=[],
                  batch_sha256=run.digest((out.parent / "batch.json").read_bytes()))
    started = time.monotonic()
    try:
        _session(out, batch, development, candidate, record)
        driver.collect(out, record)
        record.update(timing.summarize(out, record, model["adapter"]))
        for path in [out / "config.json", out / "resources.txt", *out.glob("*/metrics.json"), *out.glob("*/prompt.txt")]:
            record["artifacts"][str(path.relative_to(out))] = run.digest(path.read_bytes())
        dump(out / "run.json", record)
        return audit(out, batch)
    except Exception as error:
        record["stop_class"] = "infrastructure_error"
        record["infrastructure_errors"].append(repr(error))
        record.setdefault("elapsed", time.monotonic() - started)
        dump(out / "run.json", record)
        raise


def audit(out, batch):
    """Replay role, prompt, resource, artifact and usage evidence including every helper."""
    alias, model = _contract(batch)
    record = read(out / "run.json")
    cfg = read(out / "config.json")
    check = replay.check
    check(batch == read(out.parent / "batch.json") and record["research"] == batch["research"]
          and record["version"] == batch["version"] and record["host_python"] == batch["python"]
          and record["billing"] == billing.choose(model), "unexpected outer identity")
    check(cfg["role"] == record["role"] == "outer" and not {"case", "truth"}.intersection(cfg)
          and cfg["research_system"] == batch["research"]["system"]
          and cfg["environment"] == batch["environment"] and cfg["children"] == batch["children"]
          and cfg["model"] == dict(model, billing_effective=record["billing"]["effective"]),
          "unexpected outer client configuration")
    replay.check_infrastructure(out, batch, record, alias)
    for path, expected in record["artifacts"].items():
        replay.verify_hash(out, path, expected)
    check((out / "public.txt").read_text() == (out / "root/prompt.txt").read_text()
          == batch["environment"]["prompt"], "outer prompt mismatch")
    calls = record["calls"] + record["interrupted_calls"]
    check(all(c["tool"] in ("run_python", "delegate") for c in calls), "unexpected outer tool")
    files = {p.parent.name for p in out.glob("call-*/result.json")}
    check(len(record["calls"]) == len(files) and files == {c["id"] for c in record["calls"]},
          "outer call index mismatch")
    for event in record["calls"]:
        replay.replay_call(out / event["id"], event, None, None)
    measured = timing.summarize(out, record, model["adapter"])
    check(all(record[k] == v for k, v in measured.items()), "outer time or usage mismatch")
    agents = replay.audit_agents(out, alias, model, batch["children"], record["stop_class"], role="outer")
    return dict(agents, state="verified", seconds=record["elapsed"], stop=record["stop_class"],
                cpu_seconds=(record["cgroup"]["usage_usec"] - record["cgroup_start"]["usage_usec"]) / 1e6,
                development_sha256=record["research"]["development_sha256"],
                candidate_sha256=record["candidate_sha256"], delivery_error=record.get("delivery_error"))

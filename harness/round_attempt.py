"""Stage one leased run with the local host's frozen inputs and replay before reporting."""

import json
from pathlib import Path
import socket
import time
import uuid

from bench import run
from harness import audit, driver
from harness.common import dump, label, read
from harness.round_results import FIELDS


def _assignment(batch, job):
    fits = (job["host"] == batch["host"] == socket.gethostname().split(".")[0]
            and job["commit"] == batch["harness_commit"] and job["version"] == batch["version"]
            and job["cpuset"] in batch["cpusets"] and job["alias"] in batch["models"]
            and job["case"] in batch["order"] and type(job["round"]) is int and job["round"] > 0)
    audit.check(fits, "assignment outside frozen host plan")
    for part in (job["case"], label(batch, job["alias"], job["case"])):
        audit.check(Path(part).name == part and part != "..", "invalid assignment path")
    return {k: job[k] for k in ("round", "host", "commit", "version", "alias", "case", "cpuset")}


def _inputs(root, batch, job):
    for name in ("batch.json", "checks.json", "cases.jsonl"):
        run.require_file(root / name)
    frozen = (root / "batch.json").read_bytes()
    checks = (root / "checks.json").read_bytes()
    cases = (root / "cases.jsonl").read_bytes()
    audit.check(batch == json.loads(frozen) and run.digest(frozen) == json.loads(checks)["batch"]
                and run.digest(cases) == batch["cases_sha256"], "round preflight mismatch")
    rows = [json.loads(line) for line in cases.splitlines()]
    audit.check([r["id"] for r in rows] == batch["order"], "round cases differ from preflight")
    return {"batch.json": frozen, "checks.json": checks, "cases.jsonl": cases}, rows[batch["order"].index(job["case"])]


def stage(root, batch, job):
    """Keep repeat attempts in separate private workspaces; never persist a lease token."""
    assignment = _assignment(batch, job)
    root = root.resolve()
    files, case = _inputs(root, batch, job)
    source = root / "cases" / job["case"] / "task"
    attempts = root / "attempts"
    audit.check(source.resolve() == source and not attempts.is_symlink(), "unsafe round path")
    attempts.mkdir(mode=0o700, exist_ok=True)
    folder = attempts / uuid.uuid4().hex
    folder.mkdir(mode=0o700)
    target = folder / "cases" / job["case"]
    target.mkdir(parents=True)
    report = {"artifacts": {}}
    spec = run.stage_task(source, target, report)
    audit.check(spec == case["case"] and report["artifacts"] == case["artifacts"], "round task changed")
    for name, data in files.items():
        (folder / name).write_bytes(data)
        (folder / name).chmod(0o400)
    dump(folder / "assignment.json", dict(assignment, attempt=folder.name, batch_sha256=run.digest(files["batch.json"]),
                                          lease_sha256=run.digest(job["token"].encode())))
    (folder / "assignment.json").chmod(0o400)
    dump(folder / "progress.json", dict(halted=False))
    return folder


def execute(folder, job, truth_dir):
    """Process-pool entry point. Emit only scalar metrics validated against this assignment."""
    audit.check(folder.resolve() == folder and folder.parent.name == "attempts", "unsafe attempt directory")
    root = folder.parent.parent
    batch = read(root / "batch.json")
    assignment = _assignment(batch, job)
    files, case = _inputs(folder, batch, job)
    digest = run.digest(files["batch.json"])
    expected = dict(assignment, attempt=folder.name, batch_sha256=digest,
                    lease_sha256=run.digest(job["token"].encode()))
    status = read(folder / "progress.json")
    audit.check(read(folder / "assignment.json") == expected and not status["halted"]
                and ("round_policy" not in batch or time.monotonic() < status["lease_deadline"]),
                "stale or mismatched attempt")
    alias, key, cpuset = job["alias"], job["case"], job["cpuset"]
    model = batch["models"][alias]
    path = folder / label(batch, alias, key)
    status = driver.execute(folder, alias, key, cpuset, truth_dir)
    raw = (path / "run.json").read_bytes()
    record = json.loads(raw)
    audit.check(record["batch_sha256"] == digest and record["model"] == model["model"]
                and record["requested_effort"] == model["effort"] and record["case_name"] == key
                and record["host"] == job["host"] and record["version"] == job["version"]
                and record["cpuset"] == cpuset and record["stop_class"] == status, "wrong round run")
    if status not in ("auto", "timeout"):
        errors = record.get("infrastructure_errors")
        retry = (status == "infrastructure_error" and record.get("pressure_retry") is True
                 and record.get("mode") == "cpu" and batch["gpu"] == record.get("gpu") == "none"
                 and "overcommit" in batch.get("host_guard", {}) and record.get("host_guard") == batch["host_guard"]
                 and isinstance(errors, list) and len(errors) == 1 and isinstance(errors[0], str)
                 and bool(errors[0]) and not (path / "infra_error").exists())
        return dict(state="infrastructure_error", pressure_retry=retry)
    audit.check(record["resources"]["cpuset"] == cpuset, "round slot mismatch")
    if "round_policy" in batch:
        audit.check(record["round"] == job["round"] and record["attempt"] == folder.name
                    and record["harness_commit"] == job["commit"]
                    and record["memory_mib"] == record["resources"]["profile"]["memory_mib"]
                    and record.get("submission_policy") == batch["submission_policy"],
                    "run metadata differs from the lease")
    truth = run.read_file(truth_dir / (key + ".truth"), run.MAX_TRUTH)
    row = audit.audit_run(path, batch, case, truth, alias)
    audit.verify_hash(path, "run.json", run.digest(raw))
    audit.check(not read(folder / "progress.json")["halted"], "attempt interrupted during replay")
    row.update(assignment, state="verified", batch=str(folder.relative_to(root.parent)), label=path.name,
               model=model["model"], effort=model["effort"], run_sha256=run.digest(raw), gpu=batch["gpu"],
               slot_type=record["slot_type"] if batch["gpu"] == "none" else "E",
               memory_mib=record["resources"]["profile"]["memory_mib"])
    return {k: row[k] for k in FIELDS if k in row and not isinstance(row[k], (list, dict))}

"""Continue an interrupted development batch without rerunning its completed runs."""

import json
import tempfile
import time
from pathlib import Path

from bench import run
from harness import preflight
from harness.common import dump, label, read

HISTORY = "resume.json"
ASIDE = "aside"
# Live measurements and the command line differ between invocations; everything else must not.
# Billing is chosen again for every run; its preflight snapshot (spend so far) may change.
VOLATILE = ("gpu_status", "argv", "billing")


def devices(batch):
    if batch.get("gpu") == "none":
        if not batch.get("cpu_layout") or batch["gpu_status"] is not None:
            raise ValueError("invalid CPU-only batch")
        return None
    return {index: (gpu["uuid"], gpu["name"]) for index, gpu in batch["gpu_status"]["gpus"].items()}


def present(path):
    """Unlike Path.exists, let permission and I/O errors surface instead of reading as absent."""
    try:
        path.stat()
    except FileNotFoundError:
        return False
    return True


def verify_batch(args, cfg):
    """Refuse unless this invocation would freeze the same batch that is on disk."""
    root = args.out
    for name in ("checks.json", "cases.jsonl"):
        if not (root / name).is_file():
            raise ValueError(f"cannot resume: no {name}")
    stored = read(root / "batch.json")
    digest = run.digest((root / "batch.json").read_bytes())
    if read(root / "checks.json")["batch"] != digest:
        raise ValueError("cannot resume: preflight checks do not cover batch.json")
    if run.digest((root / "cases.jsonl").read_bytes()) != stored["cases_sha256"]:
        raise ValueError("cannot resume: cases.jsonl differs from batch.json")
    with tempfile.TemporaryDirectory(dir=root, prefix=".resume-") as work:
        current = json.loads(json.dumps(preflight.freeze(args, cfg, Path(work))[0]))
    # Coverage was frozen before dispatch, independent of later checks on this host.
    if "smoke" in stored:
        current["smoke"] = stored["smoke"]
    differ = sorted(k for k in stored.keys() | current.keys()
                    if k not in VOLATILE and (k not in stored or k not in current or stored[k] != current[k]))
    if devices(stored) != devices(current):
        differ.append("gpu devices")
    if differ:
        raise ValueError(f"cannot resume: batch differs in {', '.join(differ)}")
    return stored, digest


def inspect_run(folder, batch, key, case, digest):
    """Return (stop_class, None) for a completed run and (None, reason) for one to rerun."""
    try:
        record = read(folder / "run.json")
        errors, stop = record["infrastructure_errors"], record["stop_class"]
    except FileNotFoundError:
        return None, "no run record"
    except (ValueError, KeyError, TypeError):
        return None, "unreadable run record"
    if errors:
        return None, f"infrastructure error: {errors}"[:500]
    if present(folder / "infra_error"):
        return None, "infrastructure error marker"
    if stop not in ("auto", "timeout"):
        return None, f"stop class {stop}"
    model = batch["models"][key]
    if ([record.get(k) for k in ("batch_sha256", "case_name", "model", "requested_effort")]
            != [digest, case, model["model"], model["effort"]]):
        raise ValueError(f"cannot resume: completed run {folder.name} belongs to another batch or task")
    return stop, None


def set_aside(root, batch, digest):
    """Record the resume, then move every unfinished run dir aside. Return the completed runs."""
    done, rerun, unstarted = {}, [], []
    for case in batch["order"]:
        for key in batch["models"]:
            name = label(batch, key, case)
            if not present(root / name):
                unstarted.append(name)
                continue
            stop, reason = inspect_run(root / name, batch, key, case, digest)
            if stop:
                done[name] = stop
                continue
            number = 1
            while present(root / ASIDE / f"{name}.{number}"):
                number += 1
            rerun.append(dict(label=name, reason=reason, aside=f"{ASIDE}/{name}.{number}"))
    history = read(root / HISTORY) if present(root / HISTORY) else []
    history.append(dict(time=time.time(), batch_sha256=digest, completed=sorted(done), rerun=rerun,
                        unstarted=unstarted))
    # Written before the moves, so no run is ever set aside without a record.
    dump(root / HISTORY, history)
    (root / ASIDE).mkdir(mode=0o700, exist_ok=True)
    for entry in rerun:
        (root / entry["label"]).rename(root / entry["aside"])
    return done

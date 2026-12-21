"""Bind a CPU memory-profile transition to verified predecessor records, without scoring them."""

import json
import re
from pathlib import Path

from bench import run
from harness import audit, slots
from harness.common import CPU_BATCH, ROOT, label, read


def completed(previous, old):
    """The caller holds both predecessor locks. Progress can lag a finished worker."""
    audit.verify_hash(previous, "cases.jsonl", old["cases_sha256"])
    cases = [json.loads(line) for line in (previous / "cases.jsonl").read_text().splitlines()]
    audit.check([case["id"] for case in cases] == old["order"], "wrong predecessor case list")
    progress = read(previous / "progress.json")
    found = {}
    folders = {p.name: p for p in previous.iterdir()}
    for case in cases:
        for key in old["models"]:
            name = label(old, key, case["id"])
            if name not in folders:
                continue
            folder = folders[name]
            audit.check(folder.is_dir() and not folder.is_symlink(), "invalid predecessor folder")
            path = folder / "run.json"
            run.require_file(path)
            raw = path.read_bytes()
            record = json.loads(raw)
            audit.check(record["case_name"] == case["id"] and record["case"] == case["case"]
                        and record["truth_sha256"] == case["truth_sha256"] and record["version"] == old["version"],
                        "wrong predecessor task")
            audit.check_infrastructure(folder, old, record, key)
            if name in progress["done"]:
                audit.check(progress["done"][name] == record["stop_class"], "wrong predecessor outcome")
            found[name] = run.digest(raw)
    audit.check(progress["done"].keys() <= found.keys(), "missing predecessor result")
    return found


def freeze(previous: Path, batch: dict):
    """Freeze only a drained legacy CPU batch with otherwise identical conditions."""
    audit.check(not previous.is_symlink(), "invalid predecessor directory")
    with slots.batch_lock(previous, "dispatch"), slots.batch_lock(previous, "workers"):
        raw = (previous / "batch.json").read_bytes()
        old = json.loads(raw)
        digest = run.digest(raw)
        audit.check(read(previous / "checks.json")["batch"] == digest, "predecessor preflight mismatch")
        audit.check(old["id"] == previous.name != batch["id"] and old["config"] == CPU_BATCH
                    and re.fullmatch("[0-9a-f]{40}", old["harness_commit"]) and "predecessor" not in old
                    and batch["config"] == "configs/batches/e3-cpu-overcommit.json"
                    and batch["resources"] == "configs/resources/cpu-mixed-12g.json"
                    and batch["gpu"] == "none" and "overcommit" in batch["host_guard"] and "smoke" in old,
                    "invalid CPU predecessor")
        config = read(ROOT / CPU_BATCH)
        audit.check(old["resources"] == config["resources"] and "overcommit" not in old["host_guard"]
                    and old["host_guard"] == {k: v for k, v in batch["host_guard"].items() if k != "overcommit"},
                    "invalid predecessor memory policy")
        for path in (CPU_BATCH, old["resources"]):
            audit.verify_hash(ROOT, path, old["source"][path])
        before, after = (read(ROOT / b["resources"]) for b in (old, batch))
        audit.check(after == dict(before, purpose=after["purpose"], memory_mib=after["memory_mib"])
                    and after["memory_mib"] > before["memory_mib"], "unexpected resource change")
        # The generator commit and config path can change. cases_sha256 binds actual reference values.
        refs, current = old["reference_areas"], batch["reference_areas"]
        audit.check(refs["rule"] == current["rule"]
                    and refs["source"]["archive_sha256"] == current["source"]["archive_sha256"],
                    "predecessor references differ")
        fields = (config.keys() - {"resources", "host_guard"}) | {
            "host", "cpu_model", "cpusets", "image", "identity", "tool_manifest", "environment", "task_text",
            "submission_policy", "cases_sha256", "clients", "billing"}
        for key in fields:
            audit.check(old[key] == batch[key], f"predecessor differs in {key}")
        runs = completed(previous, old)
        audit.check(0 < len(runs) < len(old["models"]) * len(old["order"]), "expected partial CPU batch")
        return dict(batch=previous.name, batch_sha256=digest, completed=runs)

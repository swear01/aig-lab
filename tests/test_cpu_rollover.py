"""Offline evidence for continuing a drained CPU batch under a different memory limit."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from bench import run
from harness import cpu_rollover, slots
from harness.common import CPU_BATCH, ROOT, assignments, dump, label, load_config, read


class RolloverTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        d = self.previous = Path(tmp) / "old"
        d.mkdir()
        self.enterContext(patch.object(slots, "LOCK_ROOT", Path(tmp) / ".locks"))
        old, profile = load_config(ROOT / CPU_BATCH)
        new_path = "configs/batches/e3-cpu-overcommit.json"
        new, _ = load_config(ROOT / new_path)
        for b, name, config in ((old, d.name, CPU_BATCH), (new, "new", new_path)):
            b.update(id=name, config=config, host="fixture", cpu_model="fixture", gpu_status=None,
                     cpusets=b["machines"][0]["cpusets"], tool_manifest={}, smoke={}, billing={}, clients={},
                     submission_policy="test", harness_commit=run.digest(name.encode())[:40],
                     reference_areas=dict(rule="test", source=dict(archive_sha256="shared", generator_commit=name)))
            b["cpu_layout"]["host_sha256"] = run.digest(b["host"].encode())
            b["source"] = {p: run.digest((ROOT / p).read_bytes()) for p in (config, b["resources"])}
            b["source"]["harness/batch.py"] = name
            b["identity"] = dict(config_digest=b["image"]["config_digest"], layers=b["image"]["layers"],
                                 daemon_id=b["image"]["daemon_ids"][0])
        self.batch = new
        cases = [dict(id=c, case={"depth": old["depth"]}, truth_sha256="fixture") for c in old["order"]]
        raw = b"\n".join(json.dumps(c).encode() for c in cases)
        (d / "cases.jsonl").write_bytes(raw)
        old["cases_sha256"] = new["cases_sha256"] = run.digest(raw)
        dump(d / "batch.json", old)
        self.digest = run.digest((d / "batch.json").read_bytes())
        dump(d / "checks.json", dict(batch=self.digest))
        key = next(iter(old["models"]))
        model = old["models"][key]
        slot = old["cpusets"][0]
        self.name = label(old, key, old["order"][0])
        self.missing = label(old, key, old["order"][1])
        (d / self.name).mkdir()
        dump(d / "progress.json", dict(done={}, active=[[self.name, slot]], pending=1))
        events = dict(oom=0, oom_kill=0, max=0)
        cg = {"cpu.max": "400000 100000", "cpuset.cpus.effective": slot, "affinity": sorted(slots._cores(slot)),
              "pids.max": str(profile["pids"]), "pids.peak": 1, "pids.events": {"max": 0}, "usage_usec": 1,
              "memory.max": str(profile["memory_mib"] * 1024**2), "memory.swap.max": "0", "memory.events": events}
        self.path = d / self.name / "run.json"
        dump(self.path, dict(case_name=cases[0]["id"], case=cases[0]["case"], truth_sha256="fixture",
                             version=old["version"], model=model["model"], requested_effort=model["effort"],
                             stop_class="auto", infrastructure_errors=[], batch_sha256=self.digest, gpu="none",
                             mode="cpu", gpu_sampling=None, host=old["host"], cpu_model=old["cpu_model"],
                             cpuset=slot, slot_type="E", host_guard=old["host_guard"], host_min_available_mib=9000,
                             cpu_interference=dict(capacity_seconds=1), timeout=old["duration"],
                             provider_retry=old["provider_retry"], max_parallel_children=old["children"],
                             identity=old["identity"], versions=dict(image_id=old["identity"]["daemon_id"]),
                             cgroup=cg, cgroup_start=cg, memory_events=events, snapshot_ok=True,
                             billing=dict(requested="subscription", effective="subscription"),
                             resources=dict(cpuset=slot, profile=profile, sha256=old["source"][old["resources"]])))

    def test_stale_active_slot_is_verified_directly(self):
        manifest = cpu_rollover.freeze(self.previous, self.batch)
        self.assertEqual(manifest, dict(batch="old", batch_sha256=self.digest,
                                        completed={self.name: run.digest(self.path.read_bytes())}))
        self.assertTrue(self.path.is_file())
        remaining = assignments(dict(self.batch, predecessor=manifest))
        self.assertNotIn(self.name, remaining)
        self.assertIn(self.missing, remaining)

    def test_rejects_preflight_or_reference_drift(self):
        self.batch["reference_areas"]["source"]["archive_sha256"] = "other"
        with self.assertRaisesRegex(ValueError, "references differ"):
            cpu_rollover.freeze(self.previous, self.batch)
        dump(self.previous / "checks.json", dict(batch="foreign"))
        with self.assertRaisesRegex(ValueError, "preflight"):
            cpu_rollover.freeze(self.previous, self.batch)

    def test_rejects_live_or_incomplete_runs(self):
        for kind in ("dispatch", "workers"):
            with slots.batch_lock(self.previous, kind, shared=kind == "workers"), self.assertRaises(RuntimeError):
                cpu_rollover.freeze(self.previous, self.batch)
        dump(self.previous / "progress.json", dict(done={self.missing: "auto"}))
        with self.assertRaisesRegex(ValueError, "missing predecessor"):
            cpu_rollover.freeze(self.previous, self.batch)
        (self.previous / self.missing).mkdir()
        with self.assertRaises(FileNotFoundError):
            cpu_rollover.freeze(self.previous, self.batch)

    def test_rejects_mismatch_and_prior_infrastructure_error(self):
        for key in ("id", "host", "models", "cases_sha256", "duration", "image", "cpusets", "submission_policy"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                cpu_rollover.freeze(self.previous, {**self.batch, key: "old"})
        original = read(self.path)
        for change in (dict(case_name="other"), dict(batch_sha256="other"), dict(infrastructure_errors=["error"]),
                       dict(stop_class="error"), dict(snapshot_ok=False)):
            dump(self.path, {**original, **change})
            with self.subTest(key=next(iter(change))), self.assertRaises(ValueError):
                cpu_rollover.freeze(self.previous, self.batch)

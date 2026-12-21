"""A pressure preemption retries just the affected run and preserves the audit trail."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from bench import run
from harness import audit, resume
from harness.common import dump


class PressureRetryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.batch = dict(gpu="none", host_guard=dict(overcommit=dict(max_retries=1)),
                          models={"m": dict(model="fixture", effort="high")}, order=["a", "b", "c"])
        dump(self.root / "batch.json", self.batch)
        self.digest = run.digest((self.root / "batch.json").read_bytes())

    def record(self, case="a", **changes):
        folder = self.root / f"m-{case}-high"
        folder.mkdir(exist_ok=True)
        record = dict(batch_sha256=self.digest, case_name=case, model="fixture", requested_effort="high",
                      pressure_retry=True, stop_class="infrastructure_error", infrastructure_errors=["low memory"])
        dump(folder / "run.json", {**record, **changes})
        return folder

    def test_requeues_only_victim_with_independent_retry_budgets(self):
        victim = self.record()
        original = (victim / "run.json").read_bytes()
        active = self.root / "m-b-high"
        active.mkdir()
        done = self.record("c", pressure_retry=False, stop_class="auto", infrastructure_errors=[])
        completed = {done.name: "auto"}
        self.assertTrue(resume.retry_pressure(self.root, self.batch, victim.name, completed))
        self.assertFalse(victim.exists())
        self.assertEqual((self.root / "aside/m-a-high.1/run.json").read_bytes(), original)
        self.assertTrue(active.is_dir())
        self.assertTrue((done / "run.json").exists())
        entry, = audit.resume_history(self.root, self.batch)
        self.assertEqual(entry["kind"], "memory_pressure")
        self.assertEqual(entry["completed"], [done.name])
        self.assertEqual(entry["rerun"][0]["label"], victim.name)
        self.record()
        self.assertFalse(resume.retry_pressure(self.root, self.batch, victim.name, completed))
        self.record("b")
        self.assertTrue(resume.retry_pressure(self.root, self.batch, active.name, completed))
        self.assertEqual(resume.set_aside(self.root, self.batch, self.digest), completed)
        self.assertTrue((self.root / "aside/m-a-high.2/run.json").is_file())
        self.record()
        self.assertFalse(resume.retry_pressure(self.root, self.batch, victim.name, completed))
        self.assertEqual(len(audit.resume_history(self.root, self.batch)), 3)

    def test_requires_unambiguous_pressure_and_bound_run(self):
        name = self.record().name
        for changes in [dict(pressure_retry=False), dict(pressure_retry=1), dict(stop_class="auto"),
                        dict(infrastructure_errors=[]), dict(infrastructure_errors=["pressure", "docker"]),
                        dict(batch_sha256="foreign"), dict(case_name="b"), dict(model="other"),
                        dict(requested_effort="low")]:
            with self.subTest(changes=changes):
                self.record(**changes)
                self.assertFalse(resume.retry_pressure(self.root, self.batch, name, {}))
        (self.record() / "infra_error").touch()
        self.assertFalse(resume.retry_pressure(self.root, self.batch, name, {}))
        self.assertFalse((self.root / "resume.json").exists())

    def test_other_profiles_never_touch_disk(self):
        with patch.object(Path, "stat", side_effect=AssertionError), \
                patch.object(Path, "read_bytes", side_effect=AssertionError):
            for batch in ({}, dict(gpu="none", host_guard={}), dict(self.batch, gpu="shared")):
                self.assertFalse(resume.retry_pressure(self.root, batch, "m-a-high", {}))

    def test_interrupted_move_recovered_by_manual_resume(self):
        victim = self.record()
        with patch.object(Path, "rename", side_effect=OSError), self.assertRaises(OSError):
            resume.retry_pressure(self.root, self.batch, victim.name, {})
        self.assertTrue(victim.exists())
        self.assertEqual(resume.set_aside(self.root, self.batch, self.digest), {})
        first, manual = audit.resume_history(self.root, self.batch)
        self.assertEqual(first["rerun"][0]["aside"], manual["rerun"][0]["aside"])

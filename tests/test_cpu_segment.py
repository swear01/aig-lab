"""Offline tests of the drained CPU segment. No live batches or production locks."""

from contextlib import chdir
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from bench import run
from harness import audit, cpu_rollover, cpu_segment, slots
from harness.common import CPU_BATCH, ROOT, dump, fingerprint, label, load_config, read


class SegmentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name) / "legacy"
        self.out.mkdir()
        self.enterContext(patch.object(slots, "LOCK_ROOT", Path(tmp.name) / "locks"))
        self.enterContext(chdir(ROOT))
        cfg, _ = load_config(ROOT / CPU_BATCH)
        self.name = label(cfg, next(iter(cfg["models"])), cfg["order"][0])
        folder = self.out / self.name
        folder.mkdir()
        dump(folder / "run.json", {})
        self.completed = {self.name: run.digest((folder / "run.json").read_bytes())}
        cases = self.out / "cases.jsonl"
        cases.write_text("".join(json.dumps(dict(id=k, truth_sha256=k)) + "\n" for k in cfg["order"]))
        (self.out / (cfg["order"][0] + ".truth")).write_bytes(b"10")
        dump(self.out / "batch.json", dict(cfg, id=self.out.name, config=CPU_BATCH, harness_commit="old",
             source=fingerprint(ROOT / CPU_BATCH, cfg), cases_sha256=run.digest(cases.read_bytes())))
        dump(self.out / "checks.json", {"batch": run.digest((self.out / "batch.json").read_bytes())})
        dump(self.out / "progress.json", dict(done={}, active=[[self.name, "12-15"]]))

    def test_only_finished_labels_replayed_and_original_unchanged(self):
        def dispatch(cmd, *, cwd, check):
            self.assertEqual(cwd, ROOT)
            self.assertIn("-I", cmd)
            self.assertTrue(check)
            cpu_segment.replay(*map(Path, cmd[-3:]))

        before = {f: f.read_bytes() for f in self.out.rglob("*") if f.is_file()}
        with patch("subprocess.check_output", side_effect=[str(ROOT), "old", ""]), \
                patch.object(cpu_rollover, "completed", return_value=self.completed), \
                patch("subprocess.run", side_effect=dispatch), \
                patch.object(audit, "audit_run", return_value=dict(prompt_sha256="p", passed=True)) as verify:
            cpu_segment.segment_audit(self.out, self.out, ROOT)
        verify.assert_called_once()
        self.assertEqual(verify.call_args.args[0], self.out / self.name)
        self.assertEqual(before, {f: f.read_bytes() for f in before})
        self.assertFalse((self.out / "summary.json").exists())
        target = self.out / "segment-audit"
        self.assertEqual(read(target / "segment.json")["completed"], self.completed)
        self.assertEqual([r["label"] for r in read(target / "usage.json")], [self.name])
        summary = read(target / "summary.json")
        self.assertTrue(summary["partial"])
        self.assertEqual((summary["verified"], summary["segment_planned"], summary["planned"]), (1, 1, 45))
        self.assertIn("部分", (target / "summary.md").read_text())

    def test_active_locks_and_wrong_or_dirty_verifier_rejected(self):
        for kind in ("dispatch", "workers"):
            with slots.batch_lock(self.out, kind, shared=True), self.assertRaisesRegex(RuntimeError, "still running"):
                cpu_segment.segment_audit(self.out, self.out, ROOT)
        for args in ([str(ROOT), "wrong"], [str(ROOT), "old", "dirty"]):
            with patch("subprocess.check_output", side_effect=args), self.assertRaisesRegex(ValueError, "pinned"):
                cpu_segment.segment_audit(self.out, self.out, ROOT)

    def test_missing_active_label_does_not_publish(self):
        with patch("subprocess.check_output", side_effect=[str(ROOT), "old", ""]), \
                patch.object(cpu_rollover, "completed", return_value={}), self.assertRaisesRegex(ValueError, "active"):
            cpu_segment.segment_audit(self.out, self.out, ROOT)
        self.assertFalse((self.out / "segment-audit").exists())

    def test_child_imports_pinned_verifier_and_does_not_publish_on_failure(self):
        pinned = self.out.parent / "pinned"
        package = pinned / "harness"
        package.mkdir(parents=True)
        (package / "__init__.py").touch()
        (package / "audit.py").write_text("raise RuntimeError('fixture verifier')\n")
        (pinned / "bench").mkdir()
        (pinned / "bench/__init__.py").write_text("run = None\n")
        run_child = subprocess.run
        with patch("subprocess.check_output", side_effect=[str(pinned), "old", ""]), \
                patch.object(cpu_rollover, "completed", return_value=self.completed), \
                patch("subprocess.run", side_effect=lambda *a, **kw: run_child(*a, **kw, capture_output=True)), \
                self.assertRaises(subprocess.CalledProcessError) as exc:
            cpu_segment.segment_audit(self.out, self.out, pinned)
        self.assertIn(b"RuntimeError: fixture verifier", exc.exception.stderr)
        self.assertFalse((self.out / "segment-audit").exists())

"""Round staging and actual audit replay, with a synthetic isolated solver record."""

import json
import shutil
import socket
import unittest
from unittest.mock import patch

from bench import run
from harness import driver, round_attempt
from harness.common import dump, read
from harness.round_results import FIELDS
import test_harness_audit


class RoundAttemptTests(unittest.TestCase):
    def setUp(self):
        sample = test_harness_audit.AuditTests()
        self.addCleanup(sample.doCleanups)
        sample.setUp()
        self.root, self.sample, self.record = sample.out, sample.folder, sample.record
        self.job = dict(round=7, commit="a" * 40, host=socket.gethostname().split(".")[0], version="e0",
                        alias="fixture", case="taskID", cpuset="0", token="private-lease-token")
        shutil.copytree(self.sample / "task", self.root / "cases/taskID/task")
        self.batch = read(self.root / "batch.json")
        self.batch.update(host=self.job["host"], harness_commit=self.job["commit"], smoke={})
        self.record.update(host=self.job["host"], cpuset="0", snapshot_ok=True,
                           billing=dict(requested=None, effective="subscription"))
        run.save(self.sample, "workspace.tar.gz", b"snapshot", self.record)
        self.freeze()

    def freeze(self):
        dump(self.root / "batch.json", self.batch)
        digest = run.digest((self.root / "batch.json").read_bytes())
        dump(self.root / "checks.json", dict(batch=digest))
        self.record["batch_sha256"] = digest

    def solve(self, folder, alias, case, cpuset, truth_dir):
        self.assertEqual((alias, case, cpuset, truth_dir), ("fixture", "taskID", "0", self.root))
        path = folder / self.sample.name
        shutil.copytree(self.sample, path)
        dump(path / "run.json", self.record)
        return self.record["stop_class"]

    def stage(self):
        return round_attempt.stage(self.root, self.batch, self.job)

    def test_unique_attempts_and_only_audited_fields(self):
        folder = self.stage()
        self.assertNotEqual(folder, self.stage())
        self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        self.assertFalse(read(folder / "progress.json")["halted"])
        self.assertEqual({p.name for p in (folder / "cases/taskID/task").iterdir()}, set(run.PUBLIC_FILES))
        with patch.object(driver, "execute", self.solve):
            row = round_attempt.execute(folder, self.job, self.root)
        self.assertTrue(row["passed"])
        self.assertTrue(set(row) <= set(FIELDS))
        self.assertEqual((row["state"], row["round"], row["slot_type"], row["gpu"]), ("verified", 7, "E", "shared"))
        self.assertEqual(row["memory_mib"], self.record["resources"]["profile"]["memory_mib"])
        self.assertEqual(row["run_sha256"], run.digest((folder / self.sample.name / "run.json").read_bytes()))
        self.assertNotIn(self.job["token"], json.dumps(row))
        self.assertFalse(any(self.job["token"].encode() in f.read_bytes() for f in folder.rglob("*") if f.is_file()))

    def test_wrong_host_slot_revision_or_input(self):
        for key in ("case", "alias", "host", "cpuset", "commit", "version"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                round_attempt.stage(self.root, self.batch, dict(self.job, **{key: "../other"}))
        (self.root / "cases/taskID/task/task.txt").write_text("changed")
        with self.assertRaisesRegex(ValueError, "task changed"):
            self.stage()
        (self.root / "cases.jsonl").write_text("")
        with self.assertRaisesRegex(ValueError, "preflight"):
            self.stage()

    def test_symlink_cannot_redirect_attempts(self):
        (self.root / "attempts").symlink_to(self.sample)
        with self.assertRaises(ValueError):
            self.stage()

    def test_replaced_lease_or_halt_never_launches(self):
        folder = self.stage()
        with patch.object(driver, "execute") as execute:
            for key, value in (("round", 42), ("token", "replacement")):
                with self.assertRaises(ValueError):
                    round_attempt.execute(folder, dict(self.job, **{key: value}), self.root)
            dump(folder / "progress.json", dict(halted=True))
            with self.assertRaises(ValueError):
                round_attempt.execute(folder, self.job, self.root)
            execute.assert_not_called()

    def test_wrong_actual_slot_or_invalid_candidate_not_exported(self):
        with patch.object(driver, "execute", self.solve):
            self.record["cpuset"] = "other"
            with self.assertRaisesRegex(ValueError, "wrong round run"):
                round_attempt.execute(self.stage(), self.job, self.root)
            self.record["cpuset"] = "0"
            (self.sample / "candidate.aiger").write_bytes(b"wrong")
            with self.assertRaisesRegex(ValueError, "hash mismatch"):
                round_attempt.execute(self.stage(), self.job, self.root)

    def test_only_unambiguous_cpu_pressure_is_retryable(self):
        self.record.update(stop_class="infrastructure_error", pressure_retry=True, infrastructure_errors=["pressure"])
        with patch.object(driver, "execute", self.solve):
            self.assertFalse(round_attempt.execute(self.stage(), self.job, self.root)["pressure_retry"])
            self.batch.update(gpu="none", host_guard={"overcommit": {"max_retries": 2}})
            self.record.update(mode="cpu", gpu="none", host_guard=self.batch["host_guard"])
            self.freeze()
            result = round_attempt.execute(self.stage(), self.job, self.root)
            self.assertEqual(result, dict(state="infrastructure_error", pressure_retry=True))
            self.record["infrastructure_errors"].append("unrelated")
            self.assertFalse(round_attempt.execute(self.stage(), self.job, self.root)["pressure_retry"])

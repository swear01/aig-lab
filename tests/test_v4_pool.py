"""Only local fake responses and dummy parent/child processes."""
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from harness.v4 import pool
from tests import fake_provider as fake, test_agentq_codex


class Handoff(unittest.TestCase):
    @unittest.skipUnless(shutil.which("codex") and shutil.which("openssl") and hasattr(os, "pidfd_open"),
                         "requires Linux and the local fake provider client")
    def test_pause_only_launcher_during_fake_request(self):
        case = test_agentq_codex.ClientTests()
        self.addCleanup(case.doCleanups)
        command = [sys.executable, "-c", "import subprocess; subprocess.run(['cat'])"]
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as leader:
            def echo():
                leader.stdin.write(b"tunnel\n")
                leader.stdin.flush()
                self.assertTrue(select.select([leader.stdout], [], [], 5)[0])
                self.assertEqual(leader.stdout.readline(), b"tunnel\n")

            def respond(body, number):
                if number == 1:
                    pool.freeze(leader.pid, pool.proc(leader.pid)[2], command)
                    echo()
                    return test_agentq_codex.CALL
                return fake.say()

            try:
                echo()
                outcome, _, provider = case.solve(respond)
                self.assertEqual((outcome, len(provider.requests)), ("complete", 2))
                self.assertEqual(pool.proc(leader.pid)[0], "T")
                echo()
            finally:
                leader.stdin.close()
                leader.kill()

    def test_live_first_seed_and_quota_retry(self):
        # A second client can start before the original returns. Its quota
        # interruption must not cause the completed client to be repeated.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old, out = root / "old", root / "new"
            old.mkdir()
            out.mkdir()
            keys = [("a", 1), ("a", 2), ("a", 3)]
            opened = []
            lane = Mock(host=dict(prefix="old", pool="new"), old=old, out=out,
                        active={}, bad=False, old_reviewed=0)
            lane.old_active.side_effect = lambda: int(not (old / "runs.jsonl").exists())
            lane.sample.side_effect = lambda now: len(lane.active) + lane.old_active() < 2

            def complete(parent, seed):
                path = parent / "a" / f"freehand-{seed}"
                path.mkdir(parents=True)
                (path / "run.json").write_text("{}")
                pool.append(parent / "runs.jsonl", outcome="complete")

            def work(key):
                opened.append(key)
                if len(opened) == 1:
                    self.assertEqual(lane.old_active(), 1)
                    complete(old, 1)
                    (root / "quota.stop").touch()
                    pool.append(out / "runs.jsonl", outcome="infrastructure")
                else:
                    complete(out, key[1])

            def start(key, executor):
                lane.active[executor.submit(work, key)] = key
            lane.start.side_effect = start
            with patch.object(pool, "check_account", return_value=True):
                pool.schedule(root, [lane], keys, dict(seeds=[1,2,3], quota_retry_seconds=.01),
                              dict(ceilings=[2], admission_seconds=.01))
            self.assertEqual(opened, [keys[1], keys[1], keys[2]])
            self.assertTrue(all((root / f"complete-{s}").exists() for s in [1,2,3]))
            complete(out, 1)
            with self.assertRaises(RuntimeError):
                pool.route(root, [lane.host], keys)

    def test_drained_only(self):
        from harness.v4.recover import validate
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old, out = root / "old", root / "new"
            old.mkdir()
            out.mkdir()
            keys = [("a", 1), ("a", 2)]
            lane = Mock(host=dict(prefix="old", pool="new"), old=old, out=out, jobs=[],
                        record=dict(starts=[dict(cases=["a"])]))
            lane.old_active.return_value = 0
            lane.fleet.client.call.return_value = {"tasks": 0}
            folder = old / "a/freehand-1"
            folder.mkdir(parents=True)
            (folder / "run.json").write_text("{}")
            pool.append(old / "runs.jsonl", name="a", seed=1, outcome="complete")
            pool.append(out / "runs.jsonl", name="a", task="failed", outcome="infrastructure")
            with self.assertRaises(RuntimeError):
                validate(root, [lane], keys, [])
            self.assertEqual(validate(root, [lane], keys, ["failed"]), {keys[0]: "old"})
            lane.fleet.client.call.return_value = {"tasks": 1}
            with self.assertRaises(RuntimeError):
                validate(root, [lane], keys, ["failed"])

    def test_recovery_dispatches_only_the_missing_pair(self):
        from harness.v4.recover import validate
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old, out = root / "old", root / "new"
            old.mkdir()
            out.mkdir()
            keys = [("a", 1), ("a", 2)]
            lane = Mock(host=dict(prefix="old", pool="new"), old=old, out=out, active={}, bad=False,
                        jobs=[("t", *key) for key in keys], record=dict(starts=[dict(cases=["a"])]))
            lane.old_active.return_value = 0
            lane.fleet.client.call.return_value = {"tasks": 0}
            folder = out / "a/freehand-2"
            (folder / "attempt-1").mkdir(parents=True)
            (folder / "run.json").write_text("{}")
            pool.append(out / "runs.jsonl", task="new-t-2-1", name="a", seed=2, outcome="complete")
            pool.append(old / "runs.jsonl", name="a", task="old-t-1-1", outcome="infrastructure")
            pending = out / "a/freehand-1"
            (pending / "attempt-1").mkdir(parents=True)
            lane.fleet.pick.return_value = ("new-t-1-1", dict(attempt=pending / "attempt-1"))
            with self.assertRaisesRegex(RuntimeError, "collision"):
                validate(root, [lane], keys, ["old-t-1-1"])
            lane.fleet.pick.return_value = ("new-t-1-2", dict(attempt=pending / "attempt-2"))
            done = validate(root, [lane], keys, ["old-t-1-1"])
            opened = []

            def start(key, executor):
                opened.append(key)
                (pending / "run.json").write_text("{}")
                lane.active[executor.submit(lambda: None)] = key

            lane.start.side_effect = start
            lane.sample.return_value = True
            pool.schedule(root, [lane], keys, dict(seeds=[1, 2]), dict(ceilings=[1], admission_seconds=.01),
                          completed=done)
            self.assertEqual(opened, [keys[0]])
            self.assertFalse(lane.bad)

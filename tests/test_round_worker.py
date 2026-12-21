"""Exercise worker scheduling and lease ownership without running solvers."""

from concurrent.futures import FIRST_COMPLETED, Future
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from harness import round_worker as worker
from harness.common import dump, read


class RoundWorkerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.batch = dict(cpusets=["a", "b"])
        self.jobs, self.futures, self.events = [], {}, []
        self.claims = 2
        self.clock = 0
        self.enterContext(patch.object(worker.time, "monotonic", side_effect=lambda: self.clock))
        self.enterContext(patch.object(worker.round_attempt, "stage", side_effect=self.stage))
        factory = self.enterContext(patch.object(worker, "ProcessPoolExecutor"))
        self.pool = factory.return_value
        self.pool.__enter__.return_value.submit.side_effect = self.submit
        self.wait = self.enterContext(patch.object(worker, "wait", side_effect=self.complete))

    def stage(self, root, batch, job):
        folder = root / str(job["round"])
        folder.mkdir()
        dump(folder / "progress.json", dict(halted=False))
        return folder

    def submit(self, func, folder, job, truth):
        self.assertIs(func, worker.round_attempt.execute)
        future = self.futures[job["token"]] = Future()
        return future

    def complete(self, futures, *, timeout, return_when):
        self.assertEqual(return_when, FIRST_COMPLETED)
        self.assertTrue(0 < timeout <= 5)
        future = next(iter(futures))
        future.set_result({"state": "verified"})
        return SimpleNamespace(done={future})

    def rpc(self, event, **kw):
        self.assertIs(threading.current_thread(), threading.main_thread())
        self.events.append((event, kw))
        if event == "claim":
            if len(self.jobs) == self.claims:
                return {"job": None}
            n = len(self.jobs) + 1
            job = dict(round=n, cpuset=kw["cpuset"], alias="m", case="case", token=f"secret{n}")
            self.jobs.append(job)
            return {"job": job}
        if event in ("fail", "complete") and kw["token"] in self.futures:
            self.assertTrue(self.futures[kw["token"]].done())
        return {}

    def work(self, rpc=None):
        return worker.work(self.root, self.batch, self.root, rpc or self.rpc, 5)

    def test_claim_fill_refill_and_drain_no_token_on_disk(self):
        self.claims = 3

        def progress(*args, **kwargs):
            data = (self.root / "progress.json").read_text()
            self.assertNotIn("secret", data)
            self.assertEqual(len(read(self.root / "progress.json")["active"]), len(args[0]))
            self.clock += 3
            return self.complete(*args, **kwargs)

        self.wait.side_effect = progress
        self.assertEqual(self.work(), "drained")
        self.assertEqual([j["cpuset"] for j in self.jobs], ["a", "b", "a"])
        self.assertEqual([kw["attempt"] for e, kw in self.events if e == "complete"], ["1", "2", "3"])
        self.assertIn(("renew", dict(token="secret3")), self.events)
        self.assertEqual(read(self.root / "progress.json")["done"], 3)
        self.assertEqual([e for e, _ in self.events].count("claim"), 4)

    def test_backup_pause_renews_in_flight(self):
        self.batch.update(host_guard={"overcommit": {}})

        def stalled(*args, **kwargs):
            self.clock += kwargs["timeout"]
            self.wait.side_effect = self.complete
            return SimpleNamespace(done=set())

        self.wait.side_effect = stalled
        with patch.object(worker.cpu_host, "quiet", side_effect=[False, True]), \
                patch.object(worker.cpu_host, "admit", create=True, return_value=True):
            self.assertEqual(self.work(), "backup_pause")
        self.assertEqual([e for e, _ in self.events], ["claim", "renew", "complete"])

    def test_low_memory_blocks_new_claims(self):
        self.batch.update(host_guard={"overcommit": {}})
        with patch.object(worker.cpu_host, "quiet", return_value=False), \
                patch.object(worker.cpu_host, "admit", create=True, return_value=False):
            self.assertEqual(self.work(), "memory_pause")
        self.assertEqual(self.events, [])

    def test_pressure_requeues_only_one_token(self):
        def pressure(active, **kwargs):
            future = next(iter(active))
            future.set_result(dict(state="infrastructure_error", pressure_retry=True))
            self.wait.side_effect = self.complete
            return SimpleNamespace(done={future})

        def retry(event, **kw):
            reply = self.rpc(event, **kw)
            return {"retry": True} if event == "fail" else reply

        self.wait.side_effect = pressure
        self.claims = 3
        self.assertEqual(self.work(retry), "drained")
        self.assertEqual([kw for e, kw in self.events if e == "fail"],
                         [dict(token="secret1", reason="host_memory_pressure")])
        self.assertFalse(read(self.root / "2/progress.json")["halted"])
        self.assertEqual(read(self.root / "progress.json")["done"], 2)

    def test_failed_future_interrupts_sibling_before_shutdown(self):
        def failure(active, **kwargs):
            future = next(iter(active))
            future.set_exception(RuntimeError("driver error"))
            return SimpleNamespace(done={future})

        self.wait.side_effect = failure
        self.pool.__exit__.side_effect = lambda *args: self.assertTrue(read(self.root / "2/progress.json")["halted"])
        with self.assertRaisesRegex(RuntimeError, "driver error"):
            self.work()
        self.assertEqual([kw for e, kw in self.events if e == "fail"],
                         [dict(token="secret1", reason="infrastructure_error")])
        self.assertTrue(read(self.root / "progress.json")["halted"])

    def test_ambiguous_rpc_does_not_release_either_token(self):
        def disconnect(event, **kw):
            reply = self.rpc(event, **kw)
            if event == "complete":
                raise BrokenPipeError()
            return reply

        with self.assertRaises(BrokenPipeError):
            self.work(disconnect)
        self.assertTrue(read(self.root / "2/progress.json")["halted"])
        self.assertNotIn("fail", [e for e, _ in self.events])

    def test_exhausted_pressure_or_unrelated_error_halts(self):
        for pressure, reason in ((True, "host_memory_pressure"), (False, "infrastructure_error")):
            with self.subTest(pressure=pressure):
                self.jobs.clear()
                self.events.clear()
                self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

                def failed(active, **kwargs):
                    future = next(iter(active))
                    future.set_result(dict(state="infrastructure_error", pressure_retry=pressure))
                    return SimpleNamespace(done={future})

                self.wait.side_effect = failed
                with self.assertRaises(RuntimeError):
                    self.work()
                self.assertEqual([kw for e, kw in self.events if e == "fail"],
                                 [dict(token="secret1", reason=reason)])
                self.assertTrue(read(self.root / "2/progress.json")["halted"])

    def test_lost_renewal_halts_without_returning_live_leases(self):
        def timeout(active, **kwargs):
            self.clock += kwargs["timeout"]
            return SimpleNamespace(done=set())

        def lost(event, **kw):
            if event == "renew":
                raise ValueError("lost lease")
            return self.rpc(event, **kw)

        self.wait.side_effect = timeout
        with self.assertRaisesRegex(ValueError, "lost lease"):
            self.work(lost)
        for n in ("1", "2"):
            self.assertTrue(read(self.root / n / "progress.json")["halted"])
        self.assertEqual([e for e, _ in self.events], ["claim", "claim"])

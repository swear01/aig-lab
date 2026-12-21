"""Exercise pressure decisions without consuming host RAM."""

from concurrent.futures import Future
from contextlib import ExitStack
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from bench import run
from harness import audit, batch, cpu_host, driver, slots, smoke
from harness.common import ROOT, assignments, dump, label, load_config, read


class OvercommitTests(unittest.TestCase):
    def setUp(self):
        self.cfg, self.profile = load_config(ROOT / "configs/batches/e3-cpu-overcommit.json")
        self.cfg.update(host="fixture", cpu_model="fixture", identity={},
                        cpusets=self.cfg["machines"][0]["cpusets"], smoke={"first": {}})
        self.guard = self.cfg["host_guard"]
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)

    def test_invalid_overcommit_and_dispatch_watermarks(self):
        for key, value in (("admit_mib", 5000), ("shed_mib", 1000), ("max_retries", True),
                           ("sample_seconds", float("nan"))):
            guard = dict(self.guard, overcommit={**self.guard["overcommit"], key: value})
            with self.subTest(key=key), self.assertRaises(ValueError):
                cpu_host.validate(dict(self.cfg, host_guard=guard), self.profile)
        with patch.object(cpu_host, "memory", return_value=9000):
            self.assertTrue(cpu_host.admit(self.guard))
        with patch.object(cpu_host, "memory", return_value=7000), patch.object(cpu_host, "quiet", return_value=False):
            self.assertEqual(batch.dispatch(self.root, self.cfg, self.root), "memory_pause")
            self.assertTrue(read(self.root / "progress.json")["memory_pause"])

    def test_one_large_run_at_a_time_until_container_teardown(self):
        report = dict(host_min_available_mib=9000)
        with patch.object(slots, "LOCK_ROOT", self.root), patch.object(run, "container_state", return_value={"Pid": 9}), \
                patch.object(cpu_host, "memory", return_value=5000), patch.object(Path, "read_text") as read_text, \
                ExitStack() as first, ExitStack() as second:
            read_text.return_value = "0::/test"
            a, b = [cpu_host.pressure_probe(s, self.cfg, [], "fixture", 0) for s in (first, second)]
            read_text.return_value = str(1000 * 1024**2)
            a(report)
            read_text.return_value = str(9000 * 1024**2)
            with self.assertRaises(cpu_host.MemoryPressure):
                b(report)
            a(report)
            second.close()
            with self.assertRaises(cpu_host.MemoryPressure):
                a(report)
            read_text.side_effect = FileNotFoundError()
            with self.assertRaisesRegex(cpu_host.MemoryPressure, "disappeared"):
                a(report)
        self.assertEqual(report["host_min_available_mib"], 5000)

    def test_lost_init_requires_host_pressure_to_retry(self):
        with ExitStack() as stack, patch.object(cpu_host, "memory", return_value=5000) as free:
            for pid in (0, 123):
                with patch.object(run, "container_state", return_value={"Pid": pid}), \
                        patch.object(Path, "read_text", side_effect=FileNotFoundError):
                    free.return_value = 5000
                    with self.assertRaises(cpu_host.MemoryPressure):
                        cpu_host.pressure_probe(stack, self.cfg, [], "fixture", 0)
                    free.return_value = 24000
                    with self.assertRaises(OSError):
                        cpu_host.pressure_probe(stack, self.cfg, [], "fixture", 0)

    def test_ambiguous_host_kill_is_not_model_oom(self):
        r = dict(host_min_available_mib=22000, memory_events=dict(oom=4, oom_kill=4, max=160))
        cpu_host.check_run(r, self.guard)
        with self.assertRaises(cpu_host.MemoryPressure):
            cpu_host.check_run(dict(r, host_min_available_mib=4000), self.guard)
        with self.assertRaises(cpu_host.MemoryPressure):
            cpu_host.check_run(dict(r, memory_events=dict(oom=0, oom_kill=1, max=1)), self.guard)

    def test_pressure_worker_only_is_retried_and_old_segment_excluded(self):
        cfg = self.cfg
        cfg["order"] = cfg["order"][:1]
        old, victim, other = assignments(cfg)
        cfg["predecessor"] = {"completed": {old: "sha"}}
        dump(self.root / "batch.json", cfg)
        submitted = []

        def submit(fn, root, key, case, cpuset, truth):
            submitted.append(label(cfg, key, case))
            f = Future()
            if len(submitted) == 1:
                with patch.object(driver, "solve", side_effect=cpu_host.MemoryPressure("pressure")):
                    f.set_result(fn(root, key, case, cpuset, truth))
            else:
                f.set_result("auto")
            return f

        with patch.object(batch, "ProcessPoolExecutor") as pool, patch.object(cpu_host, "quiet", return_value=False), \
                patch.object(cpu_host, "admit", return_value=True):
            pool.return_value.__enter__.return_value.submit.side_effect = submit
            batch.dispatch(self.root, cfg, self.root)
        self.assertEqual(submitted, [victim, other, victim])
        self.assertEqual(read(self.root / "progress.json")["done"], {victim: "auto", other: "auto"})
        history, = audit.resume_history(self.root, cfg)
        self.assertEqual(history["kind"], "memory_pressure")
        aside = self.root / history["rerun"][0]["aside"]
        self.assertEqual(read(aside / "run.json")["stop_class"], "infrastructure_error")

    def test_rollover_first_wave_skips_completed_cases_per_model(self):
        cfg = self.cfg
        cfg["order"] = cfg["order"][:2]
        old = next(iter(assignments(cfg)))
        cfg.update(host="test", harness_commit="sha", identity={}, config="example",
                   source={k: "digest" for k in ("example", cfg["resources"], "configs/billing.json")},
                   billing={k: {"effective": "subscription"} for k in cfg["models"]},
                   predecessor={"completed": {old: "sha"}})
        first = smoke.plan(self.root / "batch", cfg)["first"]
        alias = next(iter(cfg["models"]))
        self.assertEqual(first[alias], label(cfg, alias, cfg["order"][1]))
        self.assertNotIn(old, first.values())

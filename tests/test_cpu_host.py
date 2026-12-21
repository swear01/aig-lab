"""Admission, memory pressure and backup drain on the isolated CPU track."""

from concurrent.futures import Future
from datetime import datetime
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from harness import audit, batch, cpu_host
from harness.common import ROOT, load_config, read


class CpuHostTests(unittest.TestCase):
    def setUp(self):
        self.cfg, self.profile = load_config(ROOT / "configs/batches/e3-cpu-mixed.json")
        self.guard = self.cfg["host_guard"]

    def test_three_hard_limits_share_pool_and_preserve_reserve(self):
        self.assertEqual(self.profile["memory_mib"] * 3, self.guard["pool_mib"] - 1)
        for key, value in (("pool_mib", 20000), ("minimum_free_mib", 9000), ("system_mib", True),
                           ("quiet_end", "03:59")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                cpu_host.validate(dict(self.cfg, host_guard={**self.guard, key: value}), self.profile)
        with self.assertRaises(ValueError):
            cpu_host.validate(self.cfg, dict(self.profile, memory_mib=7510))

    def test_admission_and_live_available_memory(self):
        def check(total, free, reserve):
            text = f"MemTotal: {total * 1024} kB\nMemAvailable: {free * 1024} kB\n"
            with patch.object(Path, "read_text", return_value=text):
                return cpu_host.memory(self.guard, reserve)

        self.assertEqual(check(31000, 26000, 22528), 26000)
        for args in ((30000, 28000, 22528), (31000, 24000, 22528), (31000, 9000, 7509), (31000, 2047, 0)):
            with self.subTest(args=args), self.assertRaisesRegex(RuntimeError, "insufficient"):
                check(*args)

    def test_oom_needs_evidence_of_own_limit(self):
        report = dict(host_min_available_mib=5000, memory_events=dict(max=9, oom=1, oom_kill=1))
        cpu_host.check_run(report, self.guard)
        with self.assertRaisesRegex(ValueError, "without a local"):
            cpu_host.check_run(dict(report, memory_events=dict(max=0, oom=0, oom_kill=1)), self.guard)
        with self.assertRaisesRegex(ValueError, "safety floor"):
            cpu_host.check_run(dict(report, host_min_available_mib=1500), self.guard)

    def test_drain_accounts_for_setup_and_teardown(self):
        zone = ZoneInfo(self.guard["timezone"])
        for h, m, expected in ((3, 53, False), (3, 54, True), (4, 25, True), (5, 14, True), (5, 15, False)):
            self.assertEqual(cpu_host.quiet(self.cfg, datetime(2026, 1, 1, h, m, tzinfo=zone)), expected)

    def test_pause_finishes_active_and_blocks_partial_audit(self):
        cfg = dict(self.cfg, cpusets=self.cfg["machines"][0]["cpusets"], smoke=dict(first={}))
        finished = Future()
        finished.set_result("auto")
        with tempfile.TemporaryDirectory() as temp, patch.object(batch, "ProcessPoolExecutor") as pool, \
                patch.object(cpu_host, "quiet", side_effect=[False, True]):
            root = Path(temp)
            batch.dump(root / "batch.json", cfg)
            submit = pool.return_value.__enter__.return_value.submit
            submit.return_value = finished
            self.assertEqual(batch.dispatch(root, cfg, root), "backup_pause")
            submit.assert_called_once()
            progress = read(root / "progress.json")
            self.assertTrue(progress["backup_pause"])
            self.assertEqual((progress["active"], progress["pending"], len(progress["done"])), ([], 44, 1))
            with self.assertRaisesRegex(ValueError, "cannot audit incomplete"):
                audit.audit(root, root)

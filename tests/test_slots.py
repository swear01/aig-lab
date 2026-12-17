import json
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from bench import resources
from harness import slots


class SlotTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        locks = patch.object(slots, "LOCK_ROOT", Path(directory.name))
        locks.start()
        self.addCleanup(locks.stop)
        self.profile, _ = resources.load(Path(__file__).resolve().parents[1] / "configs/resources/smoke.json")
        self.pair = dict(self.profile, cpus=2)

    def test_slots_must_be_disjoint_and_match_quota(self):
        slots.validate_slots(self.pair, ["0,2", "3-4"])
        for cpusets in ([], None, ["0-1", "1,2"], ["1-0"], ["1,1"], ["1"], ["1-3"], ["bad"]):
            with self.subTest(cpusets=cpusets), self.assertRaises(ValueError):
                slots.validate_slots(self.pair, cpusets)

    def test_partial_overlap_fails_and_releases_locks(self):
        with slots.reserve(self.pair, "1-2"):
            with self.assertRaisesRegex(RuntimeError, "cpu-1"):
                with slots.reserve(self.pair, "0,1"):
                    self.fail("accepted overlapping cores")
            with slots.reserve(self.profile, "0"):
                pass
        with slots.reserve(self.pair, "2,1"):
            pass

    @patch.object(slots, "gpu_status")
    def test_gpu_lock_and_occupancy(self, status):
        gpu = dict(self.profile, gpus=["0"])
        for inventory in ({}, {"0": {"busy": True}}):
            status.return_value = {"gpus": inventory}
            with self.assertRaisesRegex(RuntimeError, "busy or unavailable"):
                with slots.reserve(gpu, "1"):
                    self.fail("GPU was unavailable")
        status.return_value = {"gpus": {"0": {"busy": False}}}
        with slots.reserve(gpu, "1"):
            with self.assertRaisesRegex(RuntimeError, "gpu-0"):
                with slots.reserve(gpu, "2"):
                    self.fail("accepted a shared GPU")

    @patch("harness.slots.subprocess.run")
    def test_idle_compute_process_counts_as_busy(self, command):
        command.side_effect = [subprocess.CompletedProcess([], 0, "0, private-id, example, 0\n"),
                               subprocess.CompletedProcess([], 0, "private-id\n")]
        info = slots.gpu_status()
        self.assertTrue(info["gpus"]["0"]["busy"])
        self.assertNotIn("private-id", json.dumps(info))
        command.side_effect = FileNotFoundError
        self.assertFalse(slots.gpu_status()["available"])

    @patch("harness.slots.run.checked")
    def test_measure_and_limits(self, checked):
        values = {"cpu.max": f"{self.pair['cpus'] * 50000} 50000",
                  "memory.max": str(self.pair["memory_mib"] * 1024**2), "memory.swap.max": "0",
                  "pids.max": str(self.pair["pids"]), "cpuset.cpus.effective": "1-2",
                  "memory.events": {"oom": 0, "oom_kill": 0, "max": 0}, "pids.events": {"max": 0}}
        checked.return_value.stdout = json.dumps(values).encode()
        self.assertEqual(slots.measure(["docker"], "box", time.monotonic() + 1, self.pair, "1,2"), values)
        self.assertEqual(checked.call_args.args[0][:3], ["docker", "exec", "box"])
        for key, changed in (("cpu.max", "50000 50000"), ("memory.max", "max"), ("memory.swap.max", "1"),
                             ("pids.max", "1"), ("cpuset.cpus.effective", "2-3"),
                             ("memory.events", dict(values["memory.events"], oom_kill=1)),
                             ("pids.events", {"max": 1})):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, key):
                slots.validate_cgroup({**values, key: changed}, self.pair, "1,2")


if __name__ == "__main__":
    unittest.main()

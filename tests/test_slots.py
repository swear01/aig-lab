from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import tempfile
from threading import Barrier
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

    @patch("harness.slots.subprocess.run")
    def test_gpu_queries_keep_raw_output_and_ignore_unknown_devices(self, command):
        gpu = "0, device-a, example, 1024, 3\n1, device-b, example, 0, 0\n"
        apps = "device-a, 12, 256\nother, 13, 128\n"
        command.side_effect = [subprocess.CompletedProcess([], 0, data, "") for data in (gpu, apps)]
        info = slots.gpu_status(timeout=1)
        card = info["gpus"]["0"]
        self.assertEqual(card["compute_processes"], 1)
        self.assertEqual(card["processes"], [{"pid": 12, "memory_used_mib": 256}])
        self.assertEqual(card["memory_used_mib"], 1024)
        self.assertEqual(card["utilization_percent"], 3)
        self.assertEqual(info["gpus"]["1"]["compute_processes"], 0)
        self.assertEqual([q["stdout"] for q in info["queries"]], [gpu, apps])
        self.assertEqual([q["args"][1] for q in info["queries"]],
                         ["--query-gpu=index,uuid,name,memory.used,utilization.gpu",
                          "--query-compute-apps=gpu_uuid,pid,used_memory"])
        self.assertEqual([call.kwargs["timeout"] for call in command.call_args_list], [1, 1])
        self.assertTrue(all(q["seconds"] >= 0 for q in info["queries"]))

    @patch("harness.slots.subprocess.run")
    def test_gpu_query_failure_stops_run(self, command):
        good = subprocess.CompletedProcess([], 0, "0, card, model, 0, 0\n", "")
        for failure in ([FileNotFoundError()], [subprocess.TimeoutExpired("nvidia-smi", 1)],
                        [subprocess.CompletedProcess([], 1, "", "driver error")],
                        [subprocess.CompletedProcess([], 0, "", "")],
                        [subprocess.CompletedProcess([], 0, "missing,fields\n", "")],
                        [good, subprocess.CompletedProcess([], 0, "card, 12, N/A\n", "")]):
            with self.subTest(failure=failure), self.assertRaisesRegex(RuntimeError, "nvidia-smi"):
                command.side_effect = failure
                slots.gpu_status()

    @patch("harness.slots.subprocess.run")
    def test_gpu_query_timeout_is_per_query(self, command):
        command.side_effect = subprocess.TimeoutExpired("nvidia-smi", 30)
        with self.assertRaisesRegex(RuntimeError, "timed out"):
            slots.gpu_status(timeout=30)
        self.assertEqual(command.call_args.kwargs["timeout"], 30)
        try:
            slots.gpu_status(timeout=30)
        except RuntimeError as error:
            self.assertEqual(len(error.queries), 1)
            self.assertIsNone(error.queries[0]["returncode"])
            self.assertGreaterEqual(error.queries[0]["seconds"], 0)

    def fake_topology(self):
        root = slots.LOCK_ROOT / "sysfs"
        root.mkdir()
        (root / "online").write_text("0-7")
        for cpu in range(8):
            node = root / f"cpu{cpu}"
            (node / "topology").mkdir(parents=True)
            (node / "topology/thread_siblings_list").write_text(str(cpu))
            cache = node / "cache/index2"
            cache.mkdir(parents=True)
            (cache / "level").write_text("2")
            (cache / "shared_cpu_list").write_text(f"{cpu // 2 * 2}-{cpu // 2 * 2 + 1}")
        mocked = patch.object(slots, "CPU_ROOT", root)
        mocked.start()
        self.addCleanup(mocked.stop)
        return root

    def test_topology_rejects_offline_smt_or_partial_l2(self):
        root = self.fake_topology()
        slots.check_topology(self.pair, ["0,1", "2-3"])
        with self.assertRaisesRegex(ValueError, "offline"):
            slots.check_topology(self.pair, ["8-9"])
        with self.assertRaisesRegex(ValueError, "L2"):
            slots.check_topology(self.pair, ["1-2"])
        (root / "cpu3/topology/thread_siblings_list").write_text("3,7")
        with self.assertRaisesRegex(ValueError, "SMT"):
            slots.check_topology(self.pair, ["2-3"])

    def test_concurrent_slots_lock_only_cpus(self):
        gpu = dict(self.pair, gpus=["0"])
        clusters = ["0-1", "2-3", "4-5", "6-7"]
        barrier = Barrier(len(clusters), timeout=5)

        def run(cpuset):
            with slots.reserve(gpu, cpuset):
                barrier.wait()

        with ThreadPoolExecutor(max_workers=len(clusters)) as pool:
            list(pool.map(run, clusters))
        self.assertFalse(list(slots.LOCK_ROOT.glob("gpu-*.lock")))

    @patch("harness.slots.run.checked")
    def test_measure_and_limits(self, checked):
        values = {"cpu.max": f"{self.pair['cpus'] * 50000} 50000",
                  "memory.max": str(self.pair["memory_mib"] * 1024**2), "memory.swap.max": "0",
                  "pids.max": str(self.pair["pids"]), "cpuset.cpus.effective": "1-2",
                  "affinity": [1, 2], "usage_usec": 10, "pids.peak": 5,
                  "memory.events": {"oom": 0, "oom_kill": 0, "max": 0}, "pids.events": {"max": 0}}
        checked.return_value.stdout = json.dumps(values).encode()
        self.assertEqual(slots.measure(["docker"], "box", time.monotonic() + 1, self.pair, "1,2"), values)
        self.assertEqual(checked.call_args.args[0][:3], ["docker", "exec", "box"])
        for key, changed in (("cpu.max", "50000 50000"), ("memory.max", "max"), ("memory.swap.max", "1"),
                             ("pids.max", "1"), ("cpuset.cpus.effective", "2-3"),
                             ("memory.events", dict(values["memory.events"], oom_kill=-1)),
                             ("affinity", [2, 3]), ("affinity", [True, 2]), ("usage_usec", -1),
                             ("pids.events", {"max": 1}), ("pids.peak", -1)):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, key):
                slots.validate_cgroup({**values, key: changed}, self.pair, "1,2")
        # Reaching the memory limit is a model result: the limits still validate and the events are counted.
        reached = {**values, "memory.events": {"oom": 3, "oom_kill": 1, "max": 7}}
        checked.return_value.stdout = json.dumps(reached).encode()
        self.assertEqual(slots.measure(["docker"], "box", time.monotonic() + 1, self.pair, "1,2"), reached)
        self.assertEqual(slots.memory_events(values, reached), {"oom": 3, "oom_kill": 1, "max": 7})
        with self.assertRaisesRegex(ValueError, "decreased"):
            slots.memory_events(reached, values)


if __name__ == "__main__":
    unittest.main()

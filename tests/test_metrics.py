import json
from pathlib import Path
import signal
import tempfile
import threading
import unittest
from unittest.mock import patch

from harness import metrics
from harness.common import dump


def sample(count, memory, utilization):
    return {"queries": [{"stdout": str(count)}],
            "gpus": {"0": dict(compute_processes=count, memory_used_mib=memory,
                               utilization_percent=utilization)}}


class MetricsTests(unittest.TestCase):
    def test_jiffies_and_interference(self):
        data = ("cpu 99999\ncpu0 1 2 3 100 100 4 5 6 10 10\n"
                "cpu1 2 2 2 0 0 1 1 1\ncpu2 3 3 3 0 0 1 1 1\n")
        with patch.object(Path, "read_text", return_value=data):
            start = metrics.busy_jiffies({0, 1})
            self.assertEqual(start, {"cpu0": 21, "cpu1": 9})
            with self.assertRaisesRegex(RuntimeError, "missing CPU"):
                metrics.busy_jiffies({0, 3})
        result = metrics.interference(start, {"cpu0": 221, "cpu1": 109}, 500000, 2500000, 4, 100)
        self.assertEqual(result["external_cpu_seconds"], 1)
        self.assertEqual(result["capacity_seconds"], 8)
        self.assertEqual(result["fraction"], 0.125)
        with self.assertRaises(ValueError):
            metrics.interference(start, start, 1, 0, 1, 100)

    @patch("harness.metrics.slots.gpu_status")
    def test_samples_preserve_raw_queries_and_peaks(self, query):
        query.side_effect = [sample(3, 900, 75), sample(1, 1024, 12)]
        report = {"cgroup_start": {"usage_usec": 100}}
        with metrics.monitor(report, {"gpus": ["0"]}, "0", 60, 30) as stats:
            metrics.sample_gpu(stats, ["0"])
            report["cgroup"] = {"usage_usec": 200}
        json.dumps(report)
        self.assertEqual(stats["count"], 2)
        self.assertEqual(stats["samples"][1]["queries"], [{"stdout": "1"}])
        self.assertEqual(stats["peak_processes"], 3)
        self.assertEqual(stats["peak_memory_mib"], 1024)
        self.assertEqual(stats["peak_utilization_percent"], 75)
        self.assertEqual(report["cpu_interference"]["container_seconds"], .0001)
        query.assert_called_with(timeout=30)

    @patch("harness.metrics.os.getloadavg")
    @patch("harness.metrics.slots.gpu_status")
    def test_host_load_recorded_with_peak_and_at_failure(self, query, load):
        load.side_effect = [(1.0, 5.0, 2.0), (4.0, 3.0, 2.5), (130.0, 60.0, 9.0)]
        error = RuntimeError("slow")
        error.queries = []
        query.side_effect = [sample(1, 800, 45), sample(1, 800, 45), error]
        report = {"cgroup_start": {"usage_usec": 100}}
        with metrics.monitor(report, {"gpus": ["0"]}, "0", 60, 30) as stats:
            metrics.sample_gpu(stats, ["0"])
            report["cgroup"] = {"usage_usec": 200}
            with self.assertRaises(RuntimeError):
                metrics.sample_gpu(stats, ["0"])
        self.assertEqual([s["load_average"] for s in stats["samples"]], [[1.0, 5.0, 2.0], [4.0, 3.0, 2.5]])
        self.assertEqual(stats["peak_load_average"], [4.0, 5.0, 2.5])
        self.assertEqual(stats["error"]["load_average"], [130.0, 60.0, 9.0])

    @patch("harness.metrics.slots.gpu_status")
    def test_missing_requested_gpu_blocks_start(self, query):
        query.return_value = sample(1, 12, 0)
        with self.assertRaisesRegex(RuntimeError, "GPU unavailable"):
            with metrics.monitor({}, {"gpus": ["1"]}, "0", 60, 30):
                self.fail("started despite missing GPU")

    @patch("harness.metrics.slots.gpu_status")
    def test_dispatch_halt_blocks_new_and_interrupts_active_runs(self, query):
        query.return_value = sample(1, 800, 45)
        with tempfile.TemporaryDirectory() as tmp:
            progress = Path(tmp) / "progress.json"
            dump(progress, {"halted": False})
            report = {}
            with self.assertRaisesRegex(RuntimeError, "batch halted"):
                with metrics.monitor(report, {"gpus": ["0"]}, "0", .02, 1, progress):
                    dump(progress, {"halted": True})
                    # Like the adapter, catch the signal and return after cleanup.
                    with self.assertRaisesRegex(RuntimeError, "batch halted"):
                        threading.Event().wait(5)
            self.assertNotIn("error", report["gpu_sampling"])
            with self.assertRaisesRegex(RuntimeError, "batch halted"):
                with metrics.monitor({}, {"gpus": ["0"]}, "0", 60, 1, progress):
                    self.fail("started despite dispatcher halt")

    @patch("harness.metrics.slots.gpu_status")
    def test_sampling_failure_interrupts_blocked_driver(self, query):
        report = {}
        previous = signal.getsignal(signal.SIGUSR1)
        alarm = signal.getsignal(signal.SIGALRM)
        error = RuntimeError("failed query")
        error.queries = [{"returncode": 1}]
        query.side_effect = [sample(1, 800, 45), error]
        with self.assertRaisesRegex(RuntimeError, "GPU sampling failed"):
            with metrics.monitor(report, {"gpus": ["0"]}, "0", .02, 1):
                threading.Event().wait(5)
                self.fail("sampling failure did not interrupt driver")
        self.assertEqual(signal.getsignal(signal.SIGUSR1), previous)
        self.assertEqual(signal.getsignal(signal.SIGALRM), alarm)
        self.assertEqual(report["gpu_sampling"]["count"], 1)
        self.assertEqual(report["gpu_sampling"]["error"]["queries"], error.queries)

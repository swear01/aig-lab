"""Offline measurements from the two CLI event formats."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from harness import adapters, driver, timing
from harness.common import ROOT, dump, read


class TimingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.out = Path(directory.name)
        self.run = dict(start=100, elapsed=10, calls=[], interrupted_calls=[])
        self.spec = dict(adapter="pi", model="fixture", effort="requested", allowed_responses=["served"])
        self.cfg = dict(model=self.spec, children=2)
        self.root = dict(child=False, messages=[], end=110, returncode=0)

    def save(self, name, record):
        path = self.out / name
        path.mkdir()
        dump(path / "metrics.json", record)

    def test_pi_nested_work_and_overlap(self):
        message = dict(role="assistant", model="fixture", responseModel="served",
                       providerThinkingLevel="native", stopReason="stop",
                       usage=dict(reasoning=4), timestamp=101000, durationMs=2000)
        adapters.capture(dict(type="message_end", message=message), self.cfg, self.root)
        self.save("root", self.root)
        for i in range(2):
            child_turn = dict(self.root["messages"][0], timestamp=103000)
            self.save(f"child-{i}", dict(self.root, child=True, messages=[child_turn]))
        self.run["calls"] = [dict(tool="delegate", start=103, end=108),
                             dict(tool="run_python", start=106, end=108),
                             dict(tool="submit", start=108, end=109)]
        result = timing.summarize(self.out, self.run, "pi")
        clock = result["timing"]
        self.assertEqual(clock["model_wait_seconds"], 6)
        self.assertEqual(clock["model_wait_status"], "complete")
        self.assertEqual(clock["tool_total_seconds"], 8)
        self.assertEqual(clock["wall_basis"], "request_intervals")
        self.assertEqual(clock["wall_seconds"], dict(model_wait=2, tools=6, harness_other=2))
        self.assertEqual(result["inference"]["response_models"], ["served"])
        self.assertEqual(result["inference"]["provider_efforts"], ["native"])
        self.assertEqual(result["inference"]["reasoning_tokens"], 12)

    def test_pi_served_models_without_response_model(self):
        self.save("root", dict(self.root, messages=[
            {"model": "primary"}, {"model": "primary"}, {"model": None}, {"model": "<synthetic>"}, {}
        ]))
        self.save("child-0", dict(self.root, child=True, messages=[{"model": "helper"}]))
        inference = timing.summarize(self.out, self.run, "pi")["inference"]
        self.assertEqual(inference["served_models"], ["helper", "primary"])
        self.assertEqual(inference["response_models"], [])

    def test_pi_request_inside_tool_has_nonnegative_wait(self):
        self.root["messages"] = [dict(timestamp=102000, durationMs=1000)]
        self.save("root", self.root)
        self.run["calls"] = [dict(tool="delegate", start=101, end=105)]
        wall = timing.summarize(self.out, self.run, "pi")["timing"]["wall_seconds"]
        self.assertEqual(wall["model_wait"], 0.0)

        # Simulate a slightly smaller rounded union for the same nested request.
        with patch.object(timing, "union_seconds", side_effect=[4.0, 4.0 - 1e-15]):
            wall = timing.summarize(self.out, self.run, "pi")["timing"]["wall_seconds"]
        self.assertGreaterEqual(wall["model_wait"], 0.0)

    def test_claude_uses_final_usage_only(self):
        self.spec["adapter"] = "claude"
        final = dict(type="result", duration_api_ms=2500, modelUsage={"served": {}},
                     usage=dict(output_tokens_details=dict(thinking_tokens=7)))
        self.root["messages"] = [dict(model="served", usage=final["usage"])] * 2
        adapters.capture(final, self.cfg, self.root)
        self.save("root", self.root)
        self.run["calls"] = [dict(tool="run_python", start=103, end=107)]
        result = timing.summarize(self.out, self.run, "claude")
        clock = result["timing"]
        self.assertEqual(clock["model_wait_seconds"], 2.5)
        self.assertEqual(clock["wall_basis"], "root_aggregate_estimate")
        self.assertEqual(clock["wall_seconds"], dict(model_wait=2.5, tools=4, harness_other=3.5))
        self.assertEqual(result["inference"]["reasoning_tokens"], 7)
        self.assertEqual(result["inference"]["served_models"], ["served"])

    def test_partial_or_missing_evidence(self):
        self.save("root", dict(child=False, timeout=True, messages=[
            dict(durationMs=500, usage=dict(reasoning=0)), dict(usage={})]))
        self.run["interrupted_calls"] = [dict(tool="submit", start=106)]
        result = timing.summarize(self.out, self.run, "pi")
        clock = result["timing"]
        self.assertEqual(clock["model_wait_seconds"], .5)
        self.assertEqual(clock["model_wait_status"], "lower_bound")
        self.assertEqual(clock["tool_seconds"]["submit"], 4)
        self.assertIsNone(clock["wall_seconds"]["harness_other"])
        self.assertEqual(result["inference"]["reasoning_status"], "lower_bound")
        self.assertEqual(result["inference"]["response_models"], [])
        missing = timing.summarize(self.out, self.run, "claude")
        self.assertEqual(missing["timing"]["model_wait_status"], "unknown")
        self.assertIsNone(missing["inference"]["reasoning_tokens"])

    def execute_with_metrics(self, data):
        batch = dict(models={"test": self.spec}, duration=10, children=0, host="fixture",
                     provider_retry=dict(max_retries=3, base_delay_ms=2000),
                     cpu_model="fixture", gpu="shared", identity={}, version="e0",
                     environment=read(ROOT / "configs/versions/e0/environment.json"))
        dump(self.out / "batch.json", batch)

        def solve(out, batch, key, case, cpuset, truth, report, endpoint):
            self.assertIsNone(endpoint)
            report.update(start=100, elapsed=10, stop_class="timeout")
            (out / "root").mkdir()
            path = out / "root/metrics.json"
            if isinstance(data, str):
                path.write_text(data)
            else:
                dump(path, data)

        with patch.object(driver, "solve", side_effect=solve):
            status = driver.execute(self.out, "test", "case", "fixture", self.out)
        record = read(self.out / "test-case-requested/run.json")
        self.assertEqual(record["stop_class"], status)
        return record

    def test_driver_keeps_partial_stream_without_duration(self):
        data = dict(self.root, messages=[dict(timestamp=101000, durationMs=500),
                                         dict(timestamp=102000)])
        record = self.execute_with_metrics(data)
        self.assertEqual(record["stop_class"], "timeout")
        self.assertEqual(record["timing"]["model_wait_status"], "lower_bound")
        self.assertEqual(record["timing"]["model_wait_seconds"], 0.5)
        self.assertEqual(record["timing"]["wall_basis"], "unknown")

    def test_driver_preserves_run_on_corrupt_metrics(self):
        record = self.execute_with_metrics('{"messages":[')
        self.assertEqual(record["stop_class"], "infrastructure_error")
        self.assertIn("timing: JSONDecodeError", record["infrastructure_errors"][0])
        self.assertIsNone(record["timing"])
        self.assertIsNone(record["inference"])
        self.assertEqual(record["elapsed"], 10)
        self.assertEqual(record["calls"], [])

"""Verify saved Codex thread evidence and non-overlapping usage deltas."""

from pathlib import Path
import tempfile
import unittest

from harness import audit, timing
from harness.common import dump


class CodexMetricsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.out = Path(directory.name)
        self.model = dict(adapter="codex", model="fixture", effort="high", allowed_responses=["fixture"])
        self.run = dict(start=10, elapsed=8, calls=[], interrupted_calls=[])
        self.agent = dict(key="astra", child=False, requested_effort="high", model="fixture", effort="high",
                          auth="chatgpt", isolated_dynamic_tools=True, tools=["run_python", "submit", "delegate"],
                          start=10, end=18, returncode=0, finish="stop",
                          messages=[dict(time=12, model="fixture", usage=dict(
                              input=7, cacheRead=3, cacheWrite=2, output=6, reasoning=4, totalTokens=18))])

    def write(self, directory, agent):
        path = self.out / directory
        path.mkdir(exist_ok=True)
        dump(path / "metrics.json", agent)

    def replay(self, stop="auto"):
        self.write("root", self.agent)
        return audit.audit_agents(self.out, "astra", self.model, 2, stop)

    def test_deltas_include_helpers_without_inventing_provider_metrics(self):
        self.agent["messages"].append(dict(time=17, model="fixture", usage=dict(
            input=2, cacheRead=6, cacheWrite=0, output=5, reasoning=2, totalTokens=13)))
        self.write("child-1", dict(self.agent, child=True, tools=["run_python", "submit"],
                                   start=13, end=15, messages=self.agent["messages"][:1]))
        self.run["calls"] = [dict(tool="delegate", start=13, end=15)]
        row = self.replay()
        self.assertEqual(row["agents"]["root"]["total"], 31)
        self.assertEqual(row["total"], 49)
        self.assertEqual(row["reasoning"], 10)
        self.assertEqual(row["token_status"], "complete")
        self.assertEqual(row["served"], ["fixture"])
        self.assertEqual(row["provider_effort"], [])
        result = timing.summarize(self.out, self.run, "codex")
        self.assertEqual(result["inference"]["reasoning_tokens"], 10)
        self.assertEqual(result["inference"]["provider_efforts"], [])
        self.assertEqual(result["timing"]["model_wait_status"], "unknown")
        self.assertIsNone(result["timing"]["model_wait_seconds"])
        self.assertEqual(result["timing"]["wall_seconds"], dict(model_wait=None, tools=2, harness_other=None))

    def test_timeout_keeps_settled_usage_only(self):
        self.agent.pop("returncode")
        self.agent.pop("finish")
        self.agent["timeout"] = True
        row = self.replay("timeout")
        self.assertEqual((row["total"], row["token_status"]), (18, "lower_bound"))
        result = timing.summarize(self.out, self.run, "codex")
        self.assertEqual(result["inference"]["reasoning_status"], "lower_bound")
        self.agent["messages"] = []
        self.assertEqual(self.replay("timeout")["token_status"], "unknown")

    def test_reject_missing_or_inconsistent_thread_evidence(self):
        for key, bad in (("model", None), ("effort", None), ("auth", "apiKey"),
                         ("tools", [*self.agent["tools"], "shell"]), ("isolated_dynamic_tools", False),
                         ("messages", []), ("messages", [dict(self.agent["messages"][0], model="other")])):
            with self.subTest(key=key):
                self.write("root", dict(self.agent, **{key: bad}))
                with self.assertRaises(ValueError):
                    audit.audit_agents(self.out, "astra", self.model, 2, "auto")
        self.agent["messages"][0]["usage"]["totalTokens"] += 1
        with self.assertRaisesRegex(ValueError, "Codex usage mismatch"):
            self.replay()

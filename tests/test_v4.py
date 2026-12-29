from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from agentq.freehand import codex, run
from harness.common import read
from harness.v4.client import Guarded
from harness.v4.dispatch import derive
from harness.v4.fleet import Fleet
from tests import fake_provider, test_agentq_codex

PLAN = read(Path("configs/agentq/v4.json"))


class Preparation(unittest.TestCase):
    def test_delta(self):
        base = run.load(Path(PLAN["base"]))
        cfg = derive(PLAN, Path(), base["scale"], {})
        self.assertEqual({key for key in base if base[key] != cfg[key]},
                         {"authorization", "purpose", "rules", "prompt", "image"})
        self.assertEqual(cfg["prompt"].replace(PLAN["with"], PLAN["replace"]), base["prompt"])
        self.assertEqual(len(cfg["cases"]), 57)
        self.assertEqual(cfg["seeds"], [101, 102, 103, 104, 105])

    def test_subscription_cutoff_prevents_start_in_other_client(self):
        with tempfile.TemporaryDirectory() as tmp:
            gate = dict(marker=str(Path(tmp) / "stop"), stop_percent=99)
            settings = dict(gate=gate, model="fake", max_retries=0)
            active = Guarded(settings, None, None)
            active.turn = "already running"
            active.limits(dict(secondary=dict(windowDurationMins=10080, usedPercent=99)))
            with self.assertRaises(codex.Ended):
                Guarded(settings, None, None).begin("unreachable")

    @unittest.skipUnless(shutil.which("codex") and shutil.which("openssl"), "needs local client and openssl")
    def test_local_fake_only(self):
        case = test_agentq_codex.ClientTests()
        self.addCleanup(case.doCleanups)
        cfg = derive(PLAN, Path(), test_agentq_codex.CFG["scale"], {})
        pages = fake_provider.codex_pages()
        limits = pages["/backend-api/wham/usage"]["rate_limit"]
        limits["secondary_window"] = dict(limits["primary_window"], limit_window_seconds=604800)
        with patch.object(test_agentq_codex, "CFG", cfg), patch.object(run, "Freehand", Fleet), \
                patch.object(fake_provider, "codex_pages", return_value=pages):
            outcome, watched, provider = case.solve(lambda body, n: fake_provider.say())
        self.assertEqual((outcome, watched.audit()), ("complete", []))
        inputs = provider.requests[0]["body"]["input"]
        self.assertEqual([part["text"] for item in inputs if item["type"] == "message" for part in item["content"]],
                         [cfg["system_prompt"], case.prompt])


if __name__ == "__main__":
    unittest.main()

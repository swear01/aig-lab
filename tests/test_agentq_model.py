"""The real client, set up as in a batch, never sends a request for another model. No model is called: the provider is
tests/fake_provider.py. Skipped where the client is not installed."""

import json
from pathlib import Path
import shutil
import tempfile
import unittest
import unittest.mock

from agentq import agents
from agentq.freehand import run
from tests import fake_provider as fake
from tests.test_agentq_freehand import Broker, CFG

MODEL, OTHER = CFG["model"], "claude-opus-5-5"
CALL = fake.use("mcp__lab__shell")  # Without a command, the tool server answers by itself.
SWITCHES = "CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK", "CLAUDE_CODE_NO_MODEL_FALLBACK"


@unittest.skipUnless(shutil.which(CFG["client"]) and shutil.which("openssl"), "needs the client and openssl")
class ModelTests(unittest.TestCase):
    def solve(self, answer, switches=True):
        """Run one client to its end the way a batch does, and return its row and the requests that it sent."""
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        out = Path(temp.name)
        fake.login(out / "login")
        (out / "login/.local").symlink_to(Path.home() / ".local")  # The client may be installed there.
        provider = fake.Provider(out, answer)
        self.addCleanup(provider.close)
        cfg = CFG | dict(max_retries=1)
        fleet = run.Freehand(cfg, out / "socket", out, "p", [("t01", "mix12", 101)], out / "login", 65536)
        fleet.client = Broker()
        environment = fleet.environment

        def redirected(task):
            env = environment(task) | provider.env
            return env if switches else {name: value for name, value in env.items() if name not in SWITCHES}

        def direct(watched):  # It would rightly stop a client that has a proxy.
            watched.checked = True
        task, spec = fleet.pick(0)
        spec["attempt"].mkdir(parents=True)
        (spec["attempt"] / "truth").write_text("")
        with unittest.mock.patch.object(fleet, "environment", redirected), unittest.mock.patch.object(run.Watched, "direct", direct):
            watched, code, _, late = fleet.play(task, spec)
        self.assertIsNone(fleet.reason)
        return fleet.outcome(spec, watched, code, late), watched, provider

    def test_a_refusal_ends_the_run_with_its_result(self):
        for category in ("cryptanalysis", "cyber", "bio", "frontier_llm", "unknown"):
            for first in (1, 3):  # At once, or in the middle of the work.
                with self.subTest(category, first=first):
                    outcome, watched, provider = self.solve(
                        lambda body, number: CALL if number < first else fake.refuse(category))
                    self.assertEqual(set(provider.models()), {MODEL})
                    self.assertEqual((outcome, watched.refused, watched.audit()), ("complete", True, []))
                    self.assertEqual(watched.refusals, len(provider.requests) - first + 1)

    def test_work_goes_on_if_the_same_model_answers_after_a_refusal(self):
        outcome, watched, provider = self.solve(lambda body, number: fake.refuse("cryptanalysis") if number == 1 else fake.say())
        self.assertEqual(provider.models(), [MODEL, MODEL])
        self.assertEqual((outcome, watched.refusals, watched.refused, watched.text), ("complete", 1, False, "Done."))

    def test_an_overloaded_or_missing_model_is_not_replaced(self):
        for status, kind in ((529, "overloaded_error"), (404, "not_found_error"), (403, "permission_error")):
            with self.subTest(status):
                outcome, _, provider = self.solve(lambda body, number: fake.fail(status, kind))
                self.assertEqual(set(provider.models()), {MODEL})
                self.assertEqual(outcome, "infrastructure")

    def test_a_refused_summary_is_not_written_by_another_model(self):
        """The client summarizes a long conversation in the background."""
        summaries = []

        def answer(body, number):
            if number <= 2:  # The first exchange alone is never summarized.
                return CALL | dict(tokens=CFG["auto_compact_tokens"] + 50000 if number == 2 else 10)
            asked = json.dumps(body["messages"][-1])
            summaries.append("<summary>" in asked)
            return fake.refuse("cryptanalysis") if summaries[-1] else fake.say()
        outcome, watched, provider = self.solve(answer)
        self.assertTrue(any(summaries))
        self.assertEqual(set(provider.models()), {MODEL})
        self.assertEqual((outcome, watched.audit()), ("complete", []))

    def test_without_the_switches_the_runner_ends_the_client(self):
        """This also shows that the stand-in provokes the change that the switches prevent."""
        outcome, watched, provider = self.solve(
            lambda body, number: fake.refuse("cryptanalysis") if body["model"] == MODEL else CALL, switches=False)
        self.assertEqual(outcome, "invalid")
        self.assertEqual(watched.audit(), [f"other models: ['{OTHER}']"])
        self.assertLessEqual(provider.models().count(OTHER), 1)  # It may be on its way before the runner knows.


if __name__ == "__main__":
    unittest.main()

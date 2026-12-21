"""Personal API billing: config, budget fallback and cost estimates."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from harness import billing
from harness.common import ROOT, load_config, validate_billing


class BillingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cfg = billing.load()
        self.cfg["ledger"] = str(self.root / "ledger.jsonl")
        patch.object(billing, "load", return_value=self.cfg).start()
        self.addCleanup(patch.stopall)
        self.spec = dict(adapter="claude", model="claude-haiku-5-5", billing="api",
                         api=dict(key_env="KEY_ENV", expected_org="org"))

    def test_repository_configs_are_valid(self):
        for path in (ROOT / "configs/batches").glob("*.json"):
            with self.subTest(path=path.name):
                load_config(path)
        for bad in (dict(billing="free"), dict(billing="api"), dict(billing="api", api=dict(key_env="K")),
                    dict(api=dict(key_env="K", expected_org="o"))):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_billing(dict(adapter="claude", **bad))

    def test_choose_falls_back_without_ledger_or_budget(self):
        self.assertEqual(billing.choose(dict(self.spec, billing="subscription"))["effective"], "subscription")
        self.assertEqual(billing.choose(self.spec)["fallback"], "no ledger on this host")
        Path(self.cfg["ledger"]).write_text(json.dumps(dict(account="anthropic", usd=50)) + "\n")
        with patch.object(billing, "organization", return_value="org"):
            chosen = billing.choose(self.spec)
        self.assertEqual((chosen["effective"], chosen["spent_before_usd"], chosen["organization"]), ("api", 50, "org"))
        with open(self.cfg["ledger"], "a") as handle:
            handle.write(json.dumps(dict(account="anthropic", usd=140)) + "\n")
            handle.write(json.dumps(dict(account="openai", usd=500)) + "\n")
        self.assertEqual(billing.choose(self.spec)["fallback"], "budget reached")
        Path(self.cfg["ledger"]).write_text(json.dumps(dict(account="anthropic", usd=0, credit_exhausted=True)) + "\n")
        self.assertEqual(billing.choose(self.spec)["fallback"], "credit exhausted")

    def test_organization_must_match(self):
        class Response:
            headers = {"anthropic-organization-id": "other"}
            def __enter__(self): return self
            def __exit__(self, *args): pass
        with patch.dict(os.environ, KEY_ENV="secret"), patch.object(billing.urllib.request, "urlopen", return_value=Response()):
            with self.assertRaisesRegex(RuntimeError, "organization 'other'"):
                billing.organization(self.spec)
        with patch.dict(os.environ, KEY_ENV=""), self.assertRaisesRegex(RuntimeError, "KEY_ENV is not set"):
            billing.organization(self.spec)

    def test_costs_use_tiers(self):
        prices = self.cfg["prices_usd_per_mtok"]["claude-haiku-5-5"]
        small = dict(input_tokens=1000, output_tokens=1000, cache_read_input_tokens=0,
                     cache_creation=dict(ephemeral_5m_input_tokens=0, ephemeral_1h_input_tokens=1000))
        large = dict(small, cache_read_input_tokens=200000)
        self.assertAlmostEqual(billing.claude_cost(prices, small), (1000 * 0.1 + 1000 * 0.5 + 1000 * 0.2) / 1e6)
        self.assertAlmostEqual(billing.claude_cost(prices, large),
                               (1000 * 0.5 + 1000 * 2.5 + 200000 * 0.05 + 1000 * 1.0) / 1e6)
        luna = dict(model="gpt-6-luna", messages=[dict(usage=dict(input=300000, output=10, cacheRead=0, cacheWrite=0))])
        self.assertAlmostEqual(billing.call_cost(self.cfg, luna, "pi"), (300000 * 0.2 + 10 * 0.75) / 1e6)

    def test_claude_cost_ignores_placeholder_output_counts(self):
        # As recorded from the CLI: message usage has the stream-start output count, repeated per content block.
        def message(name, read, written):
            return dict(id=name, model="claude-haiku-5-5", usage=dict(
                input_tokens=2, output_tokens=7, cache_read_input_tokens=read, cache_creation_input_tokens=written,
                cache_creation=dict(ephemeral_5m_input_tokens=written, ephemeral_1h_input_tokens=0)))
        first, second = message("a", 0, 5000), message("b", 5000, 3000)
        messages = [first, first, second, dict(id="c", model="<synthetic>", usage=dict(output_tokens=0))]
        finished = dict(messages=messages, modelUsage={"claude-haiku-5-5": dict(outputTokens=4000, costUSD=0.42)})
        self.assertAlmostEqual(billing.call_cost(self.cfg, finished, "claude"), 0.42)
        # Without a result, output is bounded by prompt growth (3000), also for the last message.
        expected = (4 * 0.1 + 8000 * 0.125 + 5000 * 0.01 + 6000 * 0.5) / 1e6
        self.assertAlmostEqual(billing.call_cost(self.cfg, dict(messages=messages), "claude"), expected)
        self.assertAlmostEqual(billing.call_cost(self.cfg, dict(messages=messages, modelUsage={}), "claude"), expected)
        self.assertEqual(billing.call_cost(self.cfg, dict(messages=[]), "claude"), 0)

    def test_settle_appends_and_flags_exhausted_credit(self):
        out = self.root / "run"
        (out / "root").mkdir(parents=True)
        (out / "root" / "metrics.json").write_text(json.dumps(dict(
            is_error=True, text="Credit balance is too low", messages=[])))
        usd, exhausted = billing.settle(out, self.spec, dict(account="anthropic"), "batch/run")
        self.assertEqual((usd, exhausted), (0, True))
        entry = json.loads(Path(self.cfg["ledger"]).read_text())
        self.assertEqual((entry["account"], entry["run"], entry["credit_exhausted"]), ("anthropic", "batch/run", True))
        (out / "root" / "metrics.json").write_text(json.dumps(dict(
            model="unpriced", text="request 402 done", messages=[dict(usage=dict(input=1))])))
        usd, exhausted = billing.settle(out, dict(self.spec, adapter="pi"), dict(account="openai"), "batch/run2")
        self.assertEqual((usd, exhausted), (None, False))
        entry = json.loads(Path(self.cfg["ledger"]).read_text().splitlines()[-1])
        self.assertIsNone(entry["usd"])
        self.assertIn("cost_error", entry)


if __name__ == "__main__":
    unittest.main()

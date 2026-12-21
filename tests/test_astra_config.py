import unittest
from unittest.mock import patch

from harness import billing
from harness.common import ROOT, load_config, read


class AstraConfigTest(unittest.TestCase):
    path = ROOT / "configs/batches/e3-astra.json"

    def test_single_slot_uses_the_e3_yardstick(self):
        cfg, _ = load_config(self.path)
        original, _ = load_config(self.path.with_name("e3-explore.json"))
        self.assertEqual(set(cfg["models"]), {"astra"})
        model = cfg["models"]["astra"]
        self.assertEqual((model["adapter"], model["model"], model["effort"]), ("codex", "gpt-6.3-astra", "high"))
        self.assertEqual(billing.choose(model), dict(requested="subscription", effective="subscription"))
        original["machines"][0]["cpusets"] = original["machines"][0]["cpusets"][:1]
        self.assertEqual(cfg, dict(original, models=cfg["models"], subscription_stop_percent=30))

    def test_quota_pause_requires_one_dedicated_slot(self):
        raw = read(self.path)
        raw["machines"][0]["cpusets"].append("20-23")
        with patch("harness.common.read", side_effect=lambda p: raw if p == self.path else read(p)), \
                self.assertRaisesRegex(ValueError, "single dedicated Codex slot"):
            load_config(self.path)

    def test_require_bounded_quota(self):
        raw = read(self.path)
        with patch("harness.common.read", side_effect=lambda p: raw if p == self.path else read(p)):
            for bad in (0, 101, True, "30", None):
                raw["subscription_stop_percent"] = bad
                with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "subscription_stop_percent"):
                    load_config(self.path)
            del raw["subscription_stop_percent"]
            with self.assertRaisesRegex(ValueError, "subscription_stop_percent"):
                load_config(self.path)

    def test_other_models_use_remaining_slots(self):
        original, _ = load_config(self.path.with_name("e3-explore.json"))
        other, _ = load_config(self.path.with_name("e3-explore-three-slots.json"))
        original["machines"][0]["cpusets"] = original["machines"][0]["cpusets"][1:]
        self.assertEqual(other, original)

    def test_rejects_api_and_fallback(self):
        raw = read(self.path)
        model = raw["models"]["astra"]
        with patch("harness.common.read", side_effect=lambda p: raw if p == self.path else read(p)):
            for changes in (dict(billing="api"), dict(api=dict(key_env="KEY", expected_org="org")),
                            dict(provider="other"), dict(allowed_responses=[model["model"], "other"])):
                with self.subTest(changes=changes), patch.dict(model, changes), self.assertRaises(ValueError):
                    load_config(self.path)
            del model["billing"]
            with self.assertRaises(ValueError):
                load_config(self.path)

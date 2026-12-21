import unittest

from harness.common import ROOT, load_config


class OneHourConfigTest(unittest.TestCase):
    def test_one_hour_trials_keep_e3_cases_and_disjoint_slots(self):
        folder = ROOT / "configs/batches"
        ordinary, _ = load_config(folder / "e3-explore-three-slots.json")
        reference, _ = load_config(folder / "e3-astra.json")
        trial, _ = load_config(folder / "e3-one-hour.json")
        astra, _ = load_config(folder / "e3-astra-one-hour.json")

        self.assertEqual(ordinary["duration"], 1200)
        self.assertEqual(reference["duration"], 1200)
        models = {key: ordinary["models"][key] for key in ("luna", "sonnet")}
        self.assertEqual(trial, dict(ordinary, models=models, duration=3600))
        self.assertEqual(astra, dict(reference, duration=3600))
        self.assertEqual(len(trial["order"]), 15)
        self.assertEqual(trial["order"], astra["order"])
        self.assertEqual(trial["machines"][0]["cpusets"], ["20-23", "24-27", "28-31"])
        self.assertEqual(astra["machines"][0]["cpusets"], ["16-19"])

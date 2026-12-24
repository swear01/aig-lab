import json
from pathlib import Path
import tempfile
import unittest

from bench import resources
from harness.common import ROOT, read
from harness.relay_batch import prepare

RELAY = ROOT / "configs/baseline/relay"


class PilotTest(unittest.TestCase):
    def test_pilot_uses_the_screened_search_and_differs_only_in_budget(self):
        short, long, screen = (read(RELAY / f"{n}.json") for n in ("pilot-1800", "pilot-14400", "screen-native"))
        self.assertEqual((short["cpu_seconds"], long["cpu_seconds"]), (1800, 14400))
        for name in ("cpu_seconds", "wall_seconds"):
            for cfg in (short, long, screen):
                del cfg[name]
        self.assertEqual(short, long)
        self.assertEqual(len(short["cases"]), 15)
        for name in ("purpose", "cases", "seeds", "cpu"):
            del short[name], screen[name]
        self.assertEqual(short, screen)

    def test_cases_come_from_every_public_group(self):
        cfg = read(RELAY / "pilot-1800.json")
        cpus, _ = resources.load(ROOT / cfg["cpu"])
        self.assertEqual(cpus["cpus"], cfg["jobs"])
        with tempfile.TemporaryDirectory() as tmp:
            (name, spec), = prepare(cfg | dict(cases=["mix12"]), Path(tmp), None)
            self.assertEqual((name, spec["inputs"]), ("mix12", 12))
            self.assertTrue(json.loads((Path(tmp) / "mix12/starts/starts.json").read_text()))
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(ValueError):
            list(prepare(cfg | dict(cases=["missing"]), Path(tmp), None))


if __name__ == "__main__":
    unittest.main()

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from bench import resources
from harness.common import ROOT, read
from harness.front_score import load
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

    def test_translation_time_counts_towards_the_budget(self):
        cfg = read(RELAY / "pilot-1800.json") | dict(cases=["mix12"], charge_compile=True)
        with tempfile.TemporaryDirectory() as tmp:
            list(prepare(cfg, Path(tmp), None))
            own = read(Path(tmp) / "mix12/config.json")
            self.assertGreater(own["compile_cpu_seconds"], 0)
            self.assertLess(own["cpu_seconds"], 1800)
            self.assertGreaterEqual(1800 - own["cpu_seconds"], own["compile_cpu_seconds"])
        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(ValueError, "whole budget"):
            list(prepare(cfg | dict(cpu_seconds=1), Path(tmp), None))

    def test_long_budgets_only_add_large_shallow_starts(self):
        short, long = (read(ROOT / f"configs/baseline/{name}.json") for name in ("function", "function-long"))
        self.assertEqual(short["partition"]["splits"], 0)
        self.assertGreater(long["partition"]["splits"], 0)
        added = {"partition", "flat", "overlay"}
        self.assertEqual({k: v for k, v in short.items() if k not in added}, {k: v for k, v in long.items() if k not in added})
        self.assertEqual([short["flat"]["tries"], short["flat"]["joint_tries"], short["overlay"]["passes"]], [0, 0, 0])
        cfg = read(RELAY / "pilot-1800.json") | dict(cases=["ex267"])
        truths = []
        for extra in ({}, {"templates": "configs/baseline/function-long.json"}):
            with tempfile.TemporaryDirectory() as tmp:
                list(prepare(cfg | extra, Path(tmp), None))
                truths.append(read(Path(tmp) / "ex267/starts/triggers.json").get("truth", []))
        self.assertNotIn("classes", truths[0])
        self.assertIn("classes", truths[1])

    def test_start_batch_reads_outside_cases_and_can_be_scored(self):
        with tempfile.TemporaryDirectory() as tmp:
            data, out = Path(tmp) / "data", Path(tmp) / "out"
            shutil.copytree(ROOT / "data/templates/mix12", data / "extra")
            subprocess.run([sys.executable, "-m", "harness.start_batch", "--config", "configs/baseline/starts.json",
                            "--jobs", "2", "--data", data, "--cases", "mix12", "extra", "--out", out],
                           cwd=ROOT, check=True, stdout=subprocess.DEVNULL)
            runs = load(out)
            self.assertEqual(set(runs), {"mix12", "extra"})
            self.assertEqual(runs["mix12"], runs["extra"])
            self.assertTrue(runs["mix12"][0])


if __name__ == "__main__":
    unittest.main()

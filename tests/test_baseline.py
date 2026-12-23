import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zlib

from bench.verify import verify
from harness import baseline, baseline_batch, baseline_guest as guest

CONFIG = baseline.ROOT / "configs/baseline/cpu.json"


def pack(values, outputs):
    return b"".join(bytes(48 + (v >> bit & 1) for v in reversed(values)) + b"\n" for bit in range(outputs))


class BaselineTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="aig-baseline-")
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name)

    def test_truth_start_matches_the_table_in_both_orders(self):
        for values, outputs in (([(x & 7) * (x >> 3) for x in range(64)], 6), ([0, 1], 2), ([3] * 8, 2)):
            inputs = len(values).bit_length() - 1
            for high in (True, False):
                path = self.tmp / "start.aig"
                guest.bdd(inputs, outputs, values, path, high)
                verdict = verify(path.read_bytes(), pack(values, outputs))
                self.assertTrue(verdict["equivalent"])
                self.assertEqual(guest.size(path), (verdict["ands"], verdict["depth"]))

    def test_configuration_is_exact(self):
        good = baseline.settings(CONFIG)
        bad = [{k: v for k, v in good.items() if k != "slack"}, dict(good, extra=1), dict(good, jobs=0),
               dict(good, checkpoints_cpu_seconds=[300, 60]),
               dict(good, checkpoints_cpu_seconds=list(range(1, 12))), dict(good, flows=[]), dict(good, slack=20), dict(good, restart_probability=2.0)]
        path = self.tmp / "integer.json"
        path.write_text(json.dumps(dict(good, slack=0)))
        self.assertEqual(baseline.settings(path)["slack"], 0)
        for cfg in bad:
            path = self.tmp / "config.json"
            path.write_text(json.dumps(cfg))
            with self.assertRaises(ValueError):
                baseline.settings(path)

    def test_host_rejects_wrong_graphs_and_wrong_sizes(self):
        path = self.tmp / "and.aig"
        guest.bdd(2, 1, [0, 0, 0, 1], path)
        point = dict(budget=1, graph=base64.b64encode(zlib.compress(path.read_bytes())).decode(), ands=1, depth=1)
        case = dict(inputs=2, outputs=1, depth=64)
        check = lambda p, truth, c=case: baseline.check(dict(checkpoints=[p]), truth, c)[0][0]
        self.assertTrue(check(point, b"1000\n")["qualified"])
        self.assertFalse(check(point, b"1110\n")["qualified"])
        self.assertFalse(check(point, b"1000\n", dict(case, depth=0))["qualified"])
        self.assertIn("error", check(dict(point, ands=0), b"1000\n"))
        huge = check(dict(point, ands=100001, graph=None), b"1000\n")
        self.assertIn("unverified", huge)
        self.assertEqual((huge["qualified"], huge["ands"], huge["depth"]), (False, 100001, 1))

    def test_calibration_batch_is_complete(self):
        batch = baseline_batch.load(baseline.ROOT / "configs/baseline/calibration.json")
        for bad in (dict(cases=[1]), dict(starts=["other"]), dict(seeds=["1"]), dict(seeds=[1, 1]), dict(cases=[])):
            path = self.tmp / "batch.json"
            path.write_text(json.dumps(dict(batch, **bad)))
            with self.assertRaises(ValueError):
                baseline_batch.load(path)
        for case in batch["cases"]:
            folder = baseline.ROOT / batch["data"] / case
            self.assertTrue((folder / "ref.v").is_file())
            truth = baseline_batch.table(folder)
            sha = hashlib.sha256(truth.removesuffix(b"\n")).hexdigest()
            rows = (baseline.ROOT / "data/iwls-widths.csv").read_text().splitlines()
            self.assertIn(sha, next(row for row in rows if row.startswith(f"2026,{case},")))

    @unittest.skipUnless(os.getenv("AIG_BASELINE_TEST_CPUSET") and os.getenv("AIG_BASELINE_TEST_IMAGE"),
                         "requires the local pinned image and test CPUs")
    def test_container_search(self):
        case = self.tmp / "case"
        case.mkdir()
        (case / "task.txt").write_text("4x4 multiplier\n")
        (case / "function.py").write_text("def f(x):\n    return (x & 15) * (x >> 4)\n")
        (case / "case.json").write_text(json.dumps(dict(inputs=8, outputs=8, depth=64)))
        (case / "ref.v").write_text("module top(input [7:0] x, output [7:0] y);\n"
                                    "assign y = x[3:0] * x[7:4];\nendmodule\n")
        (self.tmp / "truth").write_bytes(pack([(x & 15) * (x >> 4) for x in range(256)], 8))
        cfg = dict(baseline.settings(CONFIG), checkpoints_cpu_seconds=[5, 20], wall_seconds=60, job_cpu_seconds=5)
        cfg["flows"] = [*cfg["flows"], "no_such_command"]
        (self.tmp / "config.json").write_text(json.dumps(cfg))
        for start in ("rtl", "truth"):
            out = self.tmp / f"out-{start}"
            subprocess.run([sys.executable, "-B", "-m", "harness.baseline", "--config", self.tmp / "config.json",
                            "--case", case, "--truth", self.tmp / "truth", "--start", start, "--seed", "1",
                            "--image", os.environ["AIG_BASELINE_TEST_IMAGE"],
                            "--cpuset", os.environ["AIG_BASELINE_TEST_CPUSET"], "--out", out],
                           cwd=baseline.ROOT, check=True)
            report = json.loads((out / "baseline.json").read_bytes())
            print(json.dumps({k: report[k] for k in ("starts", "flows", "setup_cpu_seconds", "wall_seconds")}))
            self.assertEqual(report["flows"][-1]["failed"], report["flows"][-1]["runs"])
            self.assertTrue(all(row["qualified"] for row in report["checkpoints"]))
            self.assertEqual([row["budget"] for row in report["checkpoints"]], [5, 20])


if __name__ == "__main__":
    unittest.main()

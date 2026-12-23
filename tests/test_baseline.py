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
               dict(good, checkpoints_cpu_seconds=list(range(1, 12))), dict(good, flows=[]), dict(good, templates="configs/baseline/cpu.json"), dict(good, slack=20), dict(good, restart_probability=2.0)]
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
        name = hashlib.sha256(path.read_bytes()).hexdigest()
        graphs = {name: base64.b64encode(zlib.compress(path.read_bytes())).decode()}
        point = dict(graph=name, ands=1, depth=1)
        case = dict(inputs=2, outputs=1, depth=64)
        check = lambda p, truth, c=case: baseline.check(
            dict(checkpoints=[dict(budget=1, front=[p])], graphs=graphs), truth, c)[0][0]["front"][0]
        self.assertTrue(check(point, b"1000\n")["qualified"])
        self.assertFalse(check(point, b"1110\n")["qualified"])
        self.assertFalse(check(point, b"1000\n", dict(case, depth=0))["qualified"])
        wrong = check(dict(point, ands=0), b"1000\n")
        self.assertIn("error", wrong)
        self.assertEqual((wrong["ands"], wrong["qualified"]), (1, False))
        huge = check(dict(point, ands=100001, graph=None, unverified="too large"), b"1000\n")
        self.assertIn("unverified", huge)
        self.assertEqual((huge["qualified"], huge["ands"], huge["depth"]), (False, 100001, 1))

    def test_headline_is_the_smallest_graph_within_the_depth_limit(self):
        path = self.tmp / "and.aig"
        guest.bdd(2, 1, [0, 0, 0, 1], path)
        rows = [dict(ands=a, depth=d, graph=None, unverified="") for a, d in ((9, 3), (5, 7), (4, 90))]
        point = lambda depth: baseline.check(dict(checkpoints=[dict(budget=1, front=rows)], graphs={}), b"1000\n",
                                             dict(inputs=2, outputs=1, depth=depth))[0][0]
        self.assertEqual((point(64)["ands"], point(2)["ands"], point(64)["qualified"]), (5, 9, False))

    def test_front_keeps_only_undominated_graphs(self):
        path = self.tmp / "start.aig"
        guest.bdd(2, 1, [0, 0, 0, 1], path)
        cfg = dict(baseline.settings(CONFIG), checkpoints_cpu_seconds=[1, 2])
        search = guest.Search(cfg, [path], 64, 1, 1000, 1 << 20)
        self.assertFalse(search.keep(path, 1, 1))
        search.front = []
        for ands, depth, kept in ((10, 5, True), (8, 9, True), (10, 6, False), (7, 9, True), (200, 2, True), (6, 4, True)):
            self.assertEqual(search.keep(path, ands, depth), kept)
        self.assertEqual([g[1:] for g in search.front], [(200, 2), (6, 4)])
        self.assertEqual(len(list(self.tmp.glob("front-*.aig"))), 3)  # the first start's copy remains
        current = path, 50, 4
        self.assertTrue(search.accepts(current, (path, 51, 4)))
        self.assertFalse(search.accepts(current, (path, 51, 5)))
        self.assertFalse(search.accepts(current, (path, 300, 1)))
        self.assertTrue(search.accepts(current, (path, 50, 1)))
        self.assertFalse(search.keep(path, 1001, 1))
        search.snapshot(1.5)
        self.assertEqual([len(p["front"]) for p in search.saved], [2])
        self.assertEqual([g["depth"] for g in search.saved[0]["front"]], [2, 4])

    def test_smallest_graph_within_the_limit_keeps_its_file(self):
        paths = [self.tmp / f"{i}.aig" for i in range(3)]
        for path, values in zip(paths, ([0, 0, 0, 1], [0, 1, 1, 1], [0, 1, 1, 0])):
            guest.bdd(2, 1, values, path)
        cfg = dict(baseline.settings(CONFIG), checkpoints_cpu_seconds=[1])
        search = guest.Search(cfg, [paths[0]], 64, 1, 100, 60)
        search.front = [(paths[0], 30, 5), (paths[1], 20, 60), (paths[2], 10, 90)]
        search.snapshot(2)
        self.assertEqual([g["graph"] is not None for g in search.saved[0]["front"]], [False, True, False])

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
        for start in ("function", "rtl", "truth"):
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
            for row in report["checkpoints"]:
                front = [(g["ands"], g["depth"]) for g in row["front"]]
                self.assertEqual(front, sorted(front, key=lambda g: (g[1], -g[0])))
                self.assertTrue(all((out / "graphs" / g["file"]).is_file() for g in row["front"]))
            self.assertEqual([row["budget"] for row in report["checkpoints"]], [5, 20])


if __name__ == "__main__":
    unittest.main()

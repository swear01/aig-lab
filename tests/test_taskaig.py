"""Truth tables that taskaig hands to ABC match the host's input packing."""

import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "taskaig", Path(__file__).resolve().parents[1] / "harness/images/taskaig.py")
taskaig = importlib.util.module_from_spec(spec)
spec.loader.exec_module(taskaig)


class TaskaigTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)

    def task(self, source, case):
        task = self.dir / "task"
        task.mkdir(exist_ok=True)
        (task / "function.py").write_text(source)
        (task / "case.json").write_text(json.dumps(case))
        return task

    def test_fields_and_bit_order(self):
        task = self.task("def f(a, b): return a & ~b & 1 | (a ^ b) << 1\n",
                         {"inputs": 2, "outputs": 2, "depth": 2, "fields": [1, 1]})
        # Minterm x = a + 2b, most significant minterm first: a&!b is true only at x = 1.
        self.assertEqual(taskaig.truth_tables(task), ["2", "6"])

    def test_packed_input_width(self):
        task = self.task("def f(x): return x >> 3 & 1\n", {"inputs": 4, "outputs": 1, "depth": 0})
        self.assertEqual(taskaig.truth_tables(task), ["ff00"])

    def test_build_reports_stats_and_limits(self):
        task = self.task("def f(a, b): return a & b\n",
                         {"inputs": 2, "outputs": 1, "depth": 1, "fields": [1, 1]})
        out = self.dir / "start.aig"

        def abc(args, **kwargs):
            script = args[2]
            self.assertTrue(script.startswith(f"read_truth -f {out}.truth; {taskaig.DEFAULT_FLOW};"))
            self.assertEqual(Path(f"{out}.truth").read_text(), "8\n")
            out.write_bytes(b"aig 3 2 0 1 1\n6\n\x02\x02")
            return subprocess.CompletedProcess(args, 0, "ex : i/o =    2/    1  lat =    0  and =      1  lev =  1\n", "")

        with patch.object(taskaig.subprocess, "run", side_effect=abc):
            self.assertEqual(taskaig.build(out, task),
                             dict(path=str(out), ands=1, depth=1, depth_limit=1, within_limits=True))

    def test_build_rejects_wrong_dimensions(self):
        task = self.task("def f(a, b): return a & b\n",
                         {"inputs": 2, "outputs": 1, "depth": 1, "fields": [1, 1]})
        out = self.dir / "start.aig"

        def abc(args, **kwargs):
            out.write_bytes(b"")
            return subprocess.CompletedProcess(args, 0, "ex : i/o =    3/    1  lat =    0  and =      1  lev =  1\n", "")

        with patch.object(taskaig.subprocess, "run", side_effect=abc), self.assertRaises(RuntimeError):
            taskaig.build(out, task)


if __name__ == "__main__":
    unittest.main()

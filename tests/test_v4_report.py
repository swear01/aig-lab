from pathlib import Path
import tempfile
import unittest

from harness.v4_report import kind, paired, usage
from harness.v4_watch import counts


class Analysis(unittest.TestCase):
    def test_modes(self):
        for command, expected in [(["run", "--help", "search"], "help"), (["run", "search", "--settings"], "help"),
                                  (["run", "--cpu", "--seed", "0", "x.cpp"], "cpp"),
                                  (["run", "--out", "search", "rewrite"], "string"), (["run", "search"], "search")]:
            self.assertEqual(kind(command), expected)

    def test_trace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            trial = root / "p" / "sample" / "freehand-1"
            attempt = trial / "attempt-1"
            attempt.mkdir(parents=True)
            (trial / "run.json").touch()
            (root / "p" / "task.jsonl").write_text('{"observed_at":1,"type":"assistant"}\n')
            (attempt / "engine.calls").write_text("start 7:2 72756e 736561726368\nend 7:2 3 0 1 abc\n")
            row = dict(task="task", attempt="attempt-1", front=[{"file": "abc.aig"}], broker={"cpu_seconds": 2})
            found = usage(trial, row)
            self.assertEqual((found["matches"], found["first"], found["share"]), (1, 2, .5))
            self.assertEqual(counts(root, [{"prefix":"p", "cases":["sample"]}], [1,2]), {1:[1],2:[0]})

    def test_paired(self):
        result = paired([(0.5, 0.25)] * 4, {"bootstrap_seed":1, "resamples":100})
        self.assertEqual(result["relative_percent"], -50)
        self.assertEqual(result["ci95"], [-.25, -.25])

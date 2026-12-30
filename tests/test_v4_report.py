from pathlib import Path
import hashlib
import json
import tempfile
import unittest

from harness.v4_report import audit, failure, kind, paired, usage
from harness.v4_watch import counts


class Analysis(unittest.TestCase):
    def test_modes(self):
        for command, expected in [(["run", "--help", "search"], "help"), (["run", "search", "--settings"], "help"),
                                  (["run", "--cpu", "--seed", "0", "x.cpp"], "cpp"),
                                  (["run", "--out", "search", "rewrite"], "string"), (["run", "search"], "search")]:
            self.assertEqual(kind(command), expected)

    def test_errors(self):
        self.assertEqual(failure("already exists"), "other")
        self.assertEqual(failure("cannot read input"), "read")
        self.assertEqual(kind(["run", "--unknown", "value"]), "other")

    def test_audit(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            attempt = folder / "attempt-1"
            (attempt / "circuits").mkdir(parents=True)
            (attempt / "truth").write_bytes(b"1000")
            data = b"aag 3 2 0 1 1\n2\n4\n6\n6 4 2\n"
            path = attempt / "circuits" / (hashlib.sha256(data).hexdigest() + ".aig")
            path.write_bytes(data)
            row = dict(seed=1, attempt=attempt.name, outcome="complete", audit=[], lost=None,
                       front=[dict(depth=1, ands=1, file=path.name)], broker={"cpu_seconds": 2})
            (folder / "run.json").write_text(json.dumps(row))
            self.assertEqual(audit(folder, 1)[0], [[1, 1]])
            path.write_bytes(data+b"c\n")
            with self.assertRaises(ValueError):
                audit(folder, 1)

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

    def test_summary_error_only(self):
        for error, expected in [
            ("cannot read input or input too large: d{1,2}.aig", "unexpanded pattern"),
            ("cannot read input or input too large: d*.aig", "unexpanded pattern"),
            ("cannot read input or input too large: input.aig", "read"),
            ("cannot read input or input too large: input[0].aig", "read"),
            ("read input.aag: expected end of line", "format"),
            ("front candidate differs from the reference", "equivalence"),
            ("GPU device unavailable", "device"),
            ('unexpected "quote"', "other"),
        ]:
            summary = json.dumps({"device": "cpu", "error": error})
            self.assertEqual(failure(summary), expected)
            # The recorder starts at the error key and may cut off the tail.
            fragment = '"error":' + json.dumps(error) + ',"device":"cpu","res'
            self.assertEqual(failure(fragment), expected)
        self.assertEqual(failure('"error":"incomplete device'), "incomplete summary")
        self.assertEqual(failure('{"device":"cpu"}'), "no summary")

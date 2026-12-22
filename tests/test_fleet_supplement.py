import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from harness import fleet_supplement as ext
from harness.common import read
from harness.source_catalog import CONFIG


class Supplement(unittest.TestCase):
    def setUp(self):
        self.plan = read(CONFIG)
        self.reg = dict(generator=dict(settings=ext.gen.settings(), exposure=dict(families=[]),
                                       historical_truths=[]), index=dict(development={}), reserve=[])
        self.rows = [dict(family=f, width=w, truth=f+str(w), metrics=dict(depth=1, equivalent=True), oracle=True)
                     for f, spec in self.plan["families"].items() for w in spec["parameters"]]
        self.blocked = set()

    def choose(self):
        return ext.select(self.plan, "seed", self.rows, self.reg, [], self.blocked, 1)

    def test_eligible_permutation(self):
        selection, log = self.choose()
        self.assertCountEqual([c["family"] for c in selection], self.plan["families"])
        self.assertEqual(sum(c["reason"] == "admit" for c in log), self.plan["supplement"])
        self.rows.reverse()
        self.assertEqual((selection, log), self.choose())

    def test_gate(self):
        self.reg["generator"]["exposure"]["families"] = ["ASCII"]
        self.blocked.add(ext.gen.token("family", "gcd_binary"))
        self.reg["reserve"] = ["ipow"]
        self.blocked.add(ext.gen.token("truth", "xls_find_index3"))
        self.assertFalse(self.choose()[0])

    def test_variant_fallback(self):
        chosen = self.choose()[0][0]
        chosen["metrics"]["depth"] += 1
        next_choice, log = self.choose()
        self.assertNotIn(chosen, next_choice)
        self.assertIn("depth", {c["reason"] for c in log})
        self.assertEqual(len(set(c["family"] for c in next_choice)), len(next_choice))

    def test_missing_or_bad_evidence(self):
        self.rows[0]["oracle"] = False
        with self.assertRaisesRegex(ValueError, "evidence"):
            self.choose()
        self.rows.pop()
        with self.assertRaisesRegex(ValueError, "incomplete"):
            self.choose()

    def test_replay_pins_prefix(self):
        def generate(path, reg, stage, *args):
            (path/"inputs").mkdir()
            (path/"inputs/cases.jsonl").write_text("x" if len(stage["order"]) > 1 else "changed")
            if len(stage["order"]) > 1:
                raise ValueError("exhausted distinct families for panel")

        with tempfile.TemporaryDirectory() as tmp, patch.object(ext.gen, "generate", generate):
            with self.assertRaisesRegex(ValueError, "diverged"):
                ext.replay(Path(tmp), self.reg, {}, dict(order=["a", "b"]), 1, "seed", None)

    def test_no_partial_append(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path/"draw.json").write_text(json.dumps(dict(cases=[])))
            (path/"references.json").write_text("{}")
            with self.assertRaisesRegex(ValueError, "count"):
                ext.append(path, path, dict(order=["a"]), {}, [], {})
            self.assertFalse((path/"inputs").exists())

    def test_no_early_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, "sealed"):
                ext.report(Path(tmp), {}, {}, {}, {}, None)

import csv
from pathlib import Path
import json
import shutil
import tempfile
import unittest

from harness import versions
from harness.common import ROOT, dump, read

E0, E1 = "configs/batches/e0-dev.json", "configs/batches/e1-explore.json"


class VersionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        # case A (family f): E0 10 ANDs, E1 8; case B (family g): only E0 solves it.
        self.solutions = {"e0": {"exA": [(60, 12), (64, 10)], "exB": [(40, 5)]},
                          "e1": {"exA": [(64, 8), (70, 3)], "exB": []}}
        self.refs = {"exA": {"64": 9}, "exB": {"64": 5}}
        self.run = dict(host="h", mode="gpu", resources=dict(sha256="p"), truth_sha256="t", timeout=10,
                        max_parallel_children=2, provider_retry=dict(max_retries=3, base_delay_ms=2000))
        self.write()

    def write(self, **overrides):
        for name, config in (("e0", E0), ("e1", E1)):
            root = self.base / name
            if root.exists():
                shutil.rmtree(root)
            root.mkdir()
            image = read(ROOT / config)["image"]["daemon_ids"][0]
            dump(root / "batch.json", dict(id=name, config=config, identity=dict(daemon_id=image),
                                           order=["exA", "exB"], depth=64))
            (root / "cases.jsonl").write_text("".join(
                json.dumps(dict(id=c, family=f, split="development", truth_sha256=c, case={"depth": 64},
                                references=self.refs[c])) + "\n" for c, f in (("exA", "f"), ("exB", "g"))))
            rows = []
            for case in ("exA", "exB"):
                label = f"m-{case}-high"
                sols = self.solutions[name][case]
                rows.append(dict(label=label, case=case, model="model", effort="high", state="verified",
                                 passed=bool(sols), prompt_sha256="prompt", seconds=5, total=100,
                                 reasoning=10, timing=dict(model_wait_seconds=2, model_wait_status="complete"),
                                 inference=dict(reasoning_status="complete"), token_status="complete",
                                 stop="auto") | overrides.get(f"{name}_usage", {}))
                run = dict(self.run, case_name=case, model="model", requested_effort="high",
                           versions=dict(image_id=image),
                           calls=[dict(status="passed", verdict=dict(depth=d, ands=a)) for d, a in sols]
                           + [dict(status="not_equivalent")])
                run.update(overrides.get(name, {}))
                (root / label).mkdir()
                dump(root / label / "run.json", run)
            dump(root / "usage.json", rows)

    def export(self, status=None):
        out = Path(tempfile.mkdtemp(dir=self.base)) / "result"
        code = versions.export(self.base / "e0", self.base / "e1", ROOT / E0, ROOT / E1, out)
        if status is not None:
            self.assertEqual(code, status)
        with (out / "pairs.csv").open() as stream:
            self.assertEqual(len(list(csv.DictReader(stream))), 2)
        return read(out / "pairs.json"), read(out / "summary.json"), (out / "summary.md").read_text()

    def test_metrics_follow_protocol(self):
        pairs, summary, text = self.export(0)
        a, b = pairs
        point = a["points"][0]
        self.assertEqual((point["e0_ands"], point["e1_ands"]), (10, 8))  # depth 70 is over the limit
        self.assertAlmostEqual(point["reduction"], 0.2)
        self.assertAlmostEqual(point["e0_reward"], 10 / 21)
        self.assertAlmostEqual(point["e1_reward"], 10 / 19)
        self.assertEqual((a["outcome"], b["outcome"]), ("e1_better", "e1_worse"))
        self.assertEqual(b["points"][0]["coverage"], "e0_only")
        m = summary["models"]["model"]
        self.assertEqual((m["e0_target_rate"], m["e1_target_rate"]), (1.0, 0.5))
        self.assertAlmostEqual(m["e0_reward"], (10 / 21 + 0.5) / 2)
        self.assertAlmostEqual(m["e1_reward"], (10 / 19 + 0) / 2)
        self.assertAlmostEqual(m["area_ratio_geomean"], 0.8)
        self.assertEqual(m["area_ratio_samples"], 1)
        self.assertEqual(m["points"], dict(both=1, e0_only=1, e1_only=0, neither=0))
        self.assertEqual((m["e0_total_sum"], m["e1_model_wait_sum"]), (200, 4))
        self.assertAlmostEqual(summary["overall"]["target_rate_difference"], -0.5)
        self.assertEqual(summary["cost"], "未計價，以 tokens 代替")
        self.assertIn("| model | 2/2 |", text)

    def test_incomplete_measurements_make_totals_unusable(self):
        self.write(e1_usage=dict(token_status="lower_bound",
                                 timing=dict(model_wait_seconds=1, model_wait_status="lower_bound")))
        pairs, summary, text = self.export(0)
        m = summary["models"]["model"]
        self.assertEqual((m["e0_total_sum"], m["e0_total_incomplete"]), (200, 0))
        self.assertEqual((m["e1_total_sum"], m["e1_total_incomplete"]), (None, 2))
        self.assertEqual((m["e1_model_wait_sum"], m["e1_model_wait_incomplete"]), (None, 2))
        self.assertEqual((m["e1_reasoning_sum"], m["e1_seconds_sum"]), (20, 10))
        self.assertEqual(pairs[0]["e1_total_status"], "lower_bound")
        self.assertIn("200／不可用（2 組不完整）", text)

    def test_tie_and_provisional_rule(self):
        self.solutions["e1"]["exB"] = [(64, 5)]
        self.solutions["e1"]["exA"] = [(64, 10)]
        self.write()
        pairs, _, _ = self.export(0)
        self.assertEqual([p["outcome"] for p in pairs], ["tie", "tie"])
        self.refs = {"exA": {}, "exB": {}}
        self.solutions["e1"]["exA"] = [(64, 9)]
        self.write()
        pairs, summary, _ = self.export(0)
        self.assertEqual([p["outcome"] for p in pairs], ["e1_better", "tie"])
        self.assertTrue(pairs[0]["outcome_rule"].startswith("provisional"))
        self.assertIsNone(summary["models"]["model"]["e0_reward"])

    def test_conditions_must_match(self):
        for field, value in (("host", "other"), ("timeout", 11), ("max_parallel_children", 1),
                             ("truth_sha256", "x"), ("resources", dict(sha256="q")),
                             ("provider_retry", dict(max_retries=2, base_delay_ms=2000)),
                             ("provider_retry", None)):
            with self.subTest(field=field, value=value):
                self.write(e1={field: value})
                pairs, summary, _ = self.export(1)
                self.assertEqual({p["state"] for p in pairs}, {"environment_mismatch"})
                self.assertIsNone(summary["models"]["model"]["e0_reward"])

    def test_arms_need_their_own_registered_images(self):
        self.write(e1=dict(versions=dict(image_id="other")))
        with self.assertRaisesRegex(ValueError, "another image"):
            self.export()
        self.write()
        e1 = read(self.base / "e1/batch.json")
        e0 = read(self.base / "e0/batch.json")
        for batch in (dict(e1, identity=e0["identity"]), dict(e1, config=E0)):
            dump(self.base / "e1/batch.json", batch)
            with self.assertRaises(ValueError):
                self.export()

    def test_same_cases_and_references(self):
        self.write()
        path = self.base / "e1/cases.jsonl"
        lines = path.read_text().splitlines()
        changed = json.loads(lines[0]) | {"references": {"64": 8}}
        path.write_text(json.dumps(changed) + "\n" + lines[1] + "\n")
        with self.assertRaisesRegex(ValueError, "references differs"):
            self.export()

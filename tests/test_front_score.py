import json
from pathlib import Path
import tempfile
import unittest

from harness.common import ROOT, dump, read
from harness.front_score import compare, evaluate, join, load, pareto, score, settings, virtual_best

CFG = settings(ROOT / "configs/baseline/score.json")


class FrontScoreTest(unittest.TestCase):
    def test_pareto_drops_dominated_and_deep_points(self):
        self.assertEqual(pareto([(9, 1), (3, 5), (2, 7), (4, 5), (3, 6)], 8), [[2, 7], [3, 5]])

    def test_weights_cap_and_missing_depths(self):
        best = [[2, 100], [4, 50]]
        self.assertEqual(score(best, best, 2), 0)
        # Only depth 4 differs, by 1.5: weight (1/4) / (1/2 + 1/3 + 1/4).
        self.assertAlmostEqual(score([[2, 100], [4, 75]], best, 2), 1.5 ** (3 / 13) - 1)
        # Missing depths 2-3 cost the same as a circuit beyond the cap.
        missing = score([[4, 50]], best, 2)
        self.assertAlmostEqual(missing, 2 ** (10 / 13) - 1)
        self.assertAlmostEqual(missing, score([[2, 900], [4, 50]], best, 2))
        self.assertAlmostEqual(score([], best, 2), 1)
        # Points deeper than the virtual best range do not matter.
        self.assertEqual(score([*best, [9, 50]], best, 2), 0)
        with self.assertRaises(ValueError):
            score([[2, 99]], best, 2)

    def test_zero_area_target(self):
        self.assertEqual(score([[1, 0]], [[1, 0]], 2), 0)
        self.assertAlmostEqual(score([[1, 3]], [[1, 0]], 2), 1)

    def test_evaluate_pairs_seeds_and_reports_unscored_cases(self):
        old = {"a": {1: [(2, 20)], 2: [(2, 15)]}, "b": {1: [(99, 3)], 2: [(99, 3)]}}
        new = {"a": {1: [(2, 10)], 2: [(2, 15)]}, "b": {1: [(99, 3)], 2: [(99, 3)]}}
        best = virtual_best([old, new], {"a": [(1, 40)], "c": [(1, 1)]}, 64)
        self.assertEqual(best, {"a": [[1, 40], [2, 10]], "b": []})
        report = evaluate(dict(old=old, new=new), best, CFG)
        self.assertEqual(report["unscored"], ["b"])
        self.assertLess(report["differences"]["new"]["mean"], 0)
        wires = {"a": old["a"], "b": {1: [(0, 0)], 2: [(0, 0)]}}
        self.assertEqual(evaluate(dict(old=wires), {"a": best["a"], "b": [[0, 0]]}, CFG)["unscored"], ["b"])
        with self.assertRaises(ValueError):
            evaluate(dict(old=old), {"a": best["a"]}, CFG)
        with self.assertRaises(ValueError):
            evaluate(dict(old={"b": old["b"]}), best, CFG)
        del new["a"][2]
        with self.assertRaises(ValueError):
            evaluate(dict(old=old, new=new), best, CFG)

    def test_compare_weights_cases_equally(self):
        result = compare({"a": {1: 0, 2: 0}, "b": {1: 0}}, {"a": {1: 1, 2: 1}, "b": {1: 0}}, CFG["bootstrap"])
        self.assertEqual((result["mean"], result["interval"]), (0.5, [0.5, 0.5]))

    def test_load_rejects_missing_or_unverified_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            dump(out / "batch.json", dict(config=dict(profiles=["joint"], cases=["a"], seeds=[1])))
            with self.assertRaises(FileNotFoundError):
                load(out)
            (out / "a/joint-1").mkdir(parents=True)
            run = dict(seed=1, mode="joint", front=[dict(ands=3, depth=2, equivalent=True)])
            dump(out / "a/joint-1/run.json", run)
            self.assertEqual(load(out), {"a": {1: [(2, 3)]}})
            run["front"][0]["equivalent"] = False
            dump(out / "a/joint-1/run.json", run)
            with self.assertRaises(ValueError):
                load(out)

    def test_join_parts_of_one_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Seeds 1 and 2 ran on one host and seed 3 on another; case b ran on a third.
            for part, cases, done in (("x", "a", (1, 2)), ("y", "a", (3,)), ("z", "b", (1, 2, 3))):
                for seed in done:
                    folder = Path(tmp, part, cases, f"joint-{seed}")
                    folder.mkdir(parents=True)
                    dump(folder / "run.json", dict(seed=seed, mode="joint", front=[dict(ands=seed, depth=2, equivalent=True)]))
                dump(Path(tmp, part, "batch.json"), dict(config=dict(profiles=["joint"], cases=[cases], seeds=[1, 2, 3])))
            whole = {seed: [(2, seed)] for seed in (1, 2, 3)}
            self.assertEqual(join(f"{tmp}/x@1,2:{tmp}/y@3:{tmp}/z"), {"a": whole, "b": whole})
            self.assertEqual(join(f"{tmp}/z@1,2"), {"b": {1: [(2, 1)], 2: [(2, 2)]}})
            path = Path(tmp, "z", "batch.json")  # Its configuration may list cases that ran elsewhere.
            record = json.loads(path.read_text())
            record["config"]["cases"] = ["a", "b"]
            dump(path, record | dict(starts=[dict(cases=["b"], seeds=[1, 2, 3])]))
            self.assertEqual(join(f"{tmp}/x@1,2:{tmp}/y@3:{tmp}/z"), {"a": whole, "b": whole})
            for wrong in (f"{tmp}/x@1,2:{tmp}/x@2", f"{tmp}/x@1,2:{tmp}/z", f"{tmp}/z@4", f"{tmp}/z@1,1"):
                with self.assertRaises(ValueError):
                    join(wrong)
            with self.assertRaises(FileNotFoundError):
                join(f"{tmp}/x")

    def test_load_function_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            dump(out / "batch.json", dict(batch=dict(starts=["function"], cases=["a"], seeds=[1])))
            (out / "a-function-1").mkdir()
            record = dict(status="complete", seed=1, start="function", config=dict(checkpoints_cpu_seconds=[1, 9]),
                          checkpoints=[dict(budget=9, front=[dict(ands=3, depth=2)])])
            dump(out / "a-function-1/baseline.json", record)
            self.assertEqual(load(out), {"a": {1: [(2, 3)]}})
            record["checkpoints"][0]["budget"] = 1
            dump(out / "a-function-1/baseline.json", record)
            with self.assertRaises(ValueError):
                load(out)

    def test_screen_and_confirmation_differ_only_in_seeds(self):
        a, b = (read(ROOT / f"configs/baseline/relay/{n}.json") for n in ("screen", "screen-confirm"))
        self.assertTrue(set(a.pop("seeds")).isdisjoint(b.pop("seeds")))
        self.assertEqual(a, b)


if __name__ == "__main__":
    unittest.main()

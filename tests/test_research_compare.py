import unittest

from harness.research_compare import compare, summarize_costs


def run(snapshot, area, case="x", family="one", depth=8, repeat=1):
    return dict(snapshot=snapshot, base="image", fixed="policies", split="heldout", case=case,
                family=family, depth=depth, repeat=repeat, truth="truth-" + case, task="task-" + case,
                reference=9, passed=area is not None, ands=area, seconds=15, state="verified")


class ResearchComparison(unittest.TestCase):
    def test_family_weighted_repeats_and_depths(self):
        left = [run("a", 10), run("a", 10, repeat=2), run("a", 10, depth=7),
                run("a", 10, "y"), run("a", None, "z", "two")]
        right = [run("b", 5), run("b", None, repeat=2), run("b", 0, depth=7),
                 run("b", 20, "y"), run("b", None, "z", "two")]
        report = compare(left, right[::-1], set())
        overall = report["overall"]
        self.assertEqual(overall["n_families"], 2)
        self.assertEqual(overall["cases"], 3)
        self.assertEqual(overall["left_target_rate"], .5)
        self.assertEqual(overall["right_target_rate"], .4375)
        self.assertEqual(overall["coverage"]["both"], 3)
        self.assertEqual(overall["coverage"]["neither"], 1)
        self.assertEqual(overall["left_reward"], 5 / 21)
        self.assertEqual(report["by_depth"]["7"]["right_target_rate"], 1)
        self.assertAlmostEqual(overall["family_se"]["target_rate_difference"], .0625)
        self.assertEqual(overall["ratio_samples"], 2)
        self.assertAlmostEqual(overall["area_ratio_geomean"], 1)
        self.assertEqual(report["points"][1]["right"]["ands"], 5)
        self.assertGreater(report["points"][1]["right"]["reward_sd"], 0)
        self.assertEqual(report["points"][1]["ands_difference"], -5)
        self.assertEqual(report["points"][1]["reduction"], .5)

    def test_exclusions_and_no_common_targets(self):
        left = [run("a", 1), run("a", None, "y"), run("a", 10, "z", "leaked")]
        right = [run("b", None), run("b", 1, "y"), run("b", 7, "z", "leaked")]
        report = compare(left, right, {"leaked"})
        self.assertEqual(report["excluded"], ["leaked"])
        self.assertEqual(report["overall"]["coverage"], dict(both=0, left_only=1, right_only=1, neither=0))
        self.assertIsNone(report["overall"]["reduction"])
        self.assertIsNone(report["overall"]["area_ratio_geomean"])
        self.assertIsNone(report["overall"]["family_se"]["target_rate_difference"])
        self.assertIsNone(compare(left, right, {"leaked", "one"})["overall"])

    def test_zero_base_and_unchanged_content(self):
        report = compare([run("a", 0)], [run("b", 3)], set())
        self.assertEqual(report["points"][0]["ands_difference"], 3)
        self.assertIsNone(report["points"][0]["reduction"])
        with self.assertRaisesRegex(ValueError, "unchanged"):
            compare([run("a", 0)], [run("a", 3)], set())

    def test_reject_incompatible_and_unverified_pairs(self):
        for key, change in dict(base="x", fixed="x", truth="x", task="x", family="x", split="development",
                                state="invalid", reference=1, repeat=2, depth=10).items():
            with self.subTest(key=key):
                report = compare([run("a", 5)], [run("b", 2) | {key: change}], set())
                self.assertTrue(report["unpaired"])
                self.assertIsNone(report["overall"])
        report = compare([run("a", 5), run("a", 8, "y")], [run("b", 3)], set())
        self.assertEqual(len(report["points"]), 1)
        self.assertIsNone(report["overall"])

    def test_malformed_inputs(self):
        for left in ([run("a", 5), run("a", 5)], [run("a", 5), run("b", 5, "y")],
                     [run("a", 4), run("a", 2, family="other", depth=9)],
                     [run("a", -1)], [dict(run("a", 1), passed=False)], [dict(run("a", 1), seconds=float("nan"))]):
            with self.assertRaises(ValueError):
                compare(left, [run("b", 2)], set())

    def test_costs_include_failed_outer_and_do_not_impute(self):
        first = dict(role="inner", snapshot="a", budget_seconds=30, seconds=10, total_tokens=40)
        outer = dict(first, role="outer", cpu_seconds=7, gpu_seconds=None)
        costs = summarize_costs([first, outer, dict(outer, cpu_seconds=None), dict(first, snapshot="b")])
        self.assertEqual(costs["by_role"]["outer"]["n"], 2)
        self.assertEqual(costs["stages"][1]["cumulative_outer"]["seconds"], 10)
        self.assertEqual(costs["stages"][3]["cumulative_outer"]["budget_seconds"], 60)
        self.assertEqual(costs["by_role"]["outer"]["total_tokens"], 80)
        self.assertEqual(costs["by_role"]["outer"]["missing"]["cpu_seconds"], 1)
        self.assertIsNone(costs["by_role"]["outer"]["cpu_seconds"])
        self.assertEqual(len(costs["by_snapshot"]), 3)
        with self.assertRaisesRegex(ValueError, "invalid cost"):
            summarize_costs([dict(outer, cpu_seconds=-1)])

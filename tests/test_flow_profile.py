import math
import unittest

from harness import flow_profile
from harness.common import ROOT, read
from harness.front_score import score


class FlowProfileTest(unittest.TestCase):
    def test_gain_is_the_drop_of_the_front_score(self):
        front = [[4, 100], [6, 80], [9, 60]]
        best = [[4, 40], [9, 40]]  # same depth range, below everything, within the cap
        for depth, ands in ((4, 90), (5, 85), (7, 50), (9, 59)):
            trial = [p for p in front if p[0] < depth or p[1] < ands]
            trial = sorted([*trial, [depth, ands]])
            old, new = (math.log(1 + score(f, best, 100)) for f in (front, trial))
            self.assertAlmostEqual(flow_profile.gain(front, depth, ands, 100, 64), old - new)

    def test_gain_of_dominated_and_shallower_results(self):
        front = [[4, 100], [6, 80]]
        self.assertEqual(flow_profile.gain(front, 5, 100, 2, 64), 0)
        self.assertEqual(flow_profile.gain(front, 70, 10, 2, 64), 0)
        # Depth 3 had no circuit, which counts as the cap.
        weights = sum(1 / d for d in range(3, 7))
        self.assertAlmostEqual(flow_profile.gain(front, 3, 150, 2, 64), math.log(2) / 3 / weights)

    def test_points_cover_both_ends(self):
        self.assertEqual(flow_profile.pick(list(range(9)), 3), [(0, "shallow"), (4, "middle"), (8, "deep")])
        self.assertEqual(flow_profile.pick([1], 5), [(0, "shallow")])

    def test_portfolio_prefers_complements(self):
        # b is as strong as a on the same state; only c helps on the second state.
        mean = {"a": {1: (10, 1), 2: (0, 1)}, "b": {1: (9, 1), 2: (0, 1)}, "c": {1: (0, 1), 2: (1, 1)},
                "useless": {1: (0, 5), 2: (0, 5)}}
        self.assertEqual(set(flow_profile.portfolio(mean, 4)[-1][1]), {"a", "c"})

    def test_profile_covers_the_current_flows(self):
        flows = read(ROOT / "configs/baseline/flow-profile.json")["flows"]
        self.assertEqual(len(set(flows)), len(flows))
        for name in ("fast", "cpu"):
            self.assertLessEqual(set(read(ROOT / f"configs/baseline/{name}.json")["flows"]), set(flows))

    def test_flows_are_safe_in_a_reused_session(self):
        for name in ("fast", "cpu", "flow-profile"):
            for flow in read(ROOT / f"configs/baseline/{name}.json")["flows"]:
                with self.subTest(name=name, flow=flow):
                    # GIA commands lose the names that unpermute needs, which reorders the outputs.
                    self.assertFalse("unpermute" in flow and "&" in flow)
                    self.assertEqual(flow.count("permute -S"), flow.count("unpermute"))
                    # if -x keeps a DSD manager that changes the results of later flows.
                    self.assertEqual(flow.count("if -x"), flow.count("dsd_free"))

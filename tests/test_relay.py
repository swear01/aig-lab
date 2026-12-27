from collections import Counter
import json
import math
from pathlib import Path
import random
import tempfile
import unittest

from bench.verify import verify
from harness.baseline_guest import bdd
from harness.common import ROOT
from harness.relay_guest import Flows, gain, keep
from harness.relay_logic import Window, cpu_pairs, encode


class RelayTest(unittest.TestCase):
    def setUp(self):
        self.cfg = json.loads((ROOT / "configs/baseline/relay/dev.json").read_bytes())

    def test_front_keeps_tradeoffs_not_walk_states(self):
        front = []
        for a, d in [(3, 2), (2, 4), (4, 3), (3, 2), (2, 3)]:
            keep(front, (b"graph", a, d))
        self.assertEqual([g[1:] for g in front], [(3, 2), (2, 3)])

    def test_gain_is_the_weighted_fall_of_the_log_area(self):
        front = [(b"", 100, 4), (b"", 80, 6)]
        self.assertEqual(gain(front, (b"", 100, 4)), 0)
        self.assertAlmostEqual(gain(front, (b"", 90, 5)), math.log(100 / 90) / 5)
        # A new shallowest point counts as a halved area at its own depth only.
        self.assertAlmostEqual(gain(front, (b"", 100, 3)), math.log(2) / 3)
        self.assertAlmostEqual(gain(front, (b"", 60, 7)), math.log(80 / 60) / 7)

    def test_flows_skip_only_repeats_with_the_same_result(self):
        rng, stats = random.Random(1), Counter()
        flows = Flows(["a", "b", "permute -S {seed}"], skip_repeats=True, equal_time=False, max_timeouts=0)
        picked = Counter(flows.pick(b"graph", rng, stats) for _ in range(50))
        self.assertEqual((picked["a"], picked["b"], picked["permute -S {seed}"]), (1, 1, 48))
        self.assertGreater(stats["skipped_flows"], 0)
        # Another graph starts afresh, and a graph with nothing left still gets a flow.
        self.assertEqual({flows.pick(b"other", rng, stats) for _ in range(50)}, set(flows.recipes))
        only = Flows(["a"], skip_repeats=True, equal_time=False, max_timeouts=0)
        self.assertEqual([only.pick(b"graph", rng, stats) for _ in range(2)], ["a", "a"])

    def test_flows_share_time_equally(self):
        rng, stats = random.Random(1), Counter()
        cost = {"slow": 10, "quick": 1}
        flows = Flows(list(cost), skip_repeats=False, equal_time=True, max_timeouts=0)
        spent = Counter()
        for _ in range(110):
            recipe = flows.pick(b"graph", rng, stats)
            flows.finish(recipe, cost[recipe], False)
            spent[recipe] += cost[recipe]
        self.assertLessEqual(abs(spent["slow"] - spent["quick"]), 10)
        # Workers that choose at the same moment get different flows.
        self.assertEqual({flows.pick(b"graph", rng, stats) for _ in range(2)}, set(cost))

    def test_flows_that_keep_timing_out_are_dropped(self):
        rng, stats = random.Random(1), Counter()
        flows = Flows(["slow", "mixed", "quick"], skip_repeats=False, equal_time=False, max_timeouts=2)
        for _ in range(200):
            recipe = flows.pick(b"graph", rng, stats)
            count = flows.late[recipe]
            flows.finish(recipe, 1, recipe == "slow" or recipe == "mixed" and count == 0)
        self.assertEqual((flows.late["slow"], flows.late["quick"]), (2, 0))
        self.assertEqual({flows.pick(b"graph", rng, stats) for _ in range(50)}, {"mixed", "quick"})
        # A run cut off by the end of the search counts neither way.
        flows.finish("slow", 1, None)
        self.assertEqual(flows.late["slow"], 2)
        # If every flow is dropped, one still runs.
        only = Flows(["a"], skip_repeats=False, equal_time=False, max_timeouts=1)
        only.finish("a", 1, True)
        self.assertEqual(only.pick(b"graph", rng, stats), "a")

    def test_one_gate_resynthesis(self):
        # (a & b) & (a & c) -> (a & b) & c
        graph, _, _ = encode([1, 2, 3], [12], {4: (2, 4), 5: (2, 6), 6: (8, 10)})
        w = Window(graph)
        root = w.outputs[0] >> 1
        factors = list(w.factors([1, 2, 3, 4, 5], 128, 127))
        pairs = list(cpu_pairs(factors, Counter(), float("inf")))
        self.assertIn((10, 6), pairs)
        trial, area, depth = w.replace(root, (10, 6), None, 0)
        self.assertTrue(verify(trial, b"10000000\n")["equivalent"])
        self.assertEqual((area, depth), (2, 2))

    def test_negated_pair_and_outer_factor(self):
        # c & ~(a & b), with a complemented PO as well.
        graph, _, _ = encode([1, 2, 3], [10, 11], {4: (2, 4), 5: (9, 6)})
        w = Window(graph)
        factors = list(w.factors([1, 2, 3], 112, 143))
        windows = dict(w.windows([1, 2, 3], factors, 112, 2, self.cfg))
        self.assertIn((4, 2), list(cpu_pairs(windows[6], Counter(), float("inf"))))
        trial, area, depth = w.replace(5, (4, 2), 6, 0)
        self.assertTrue(verify(trial, b"01110000\n10001111\n")["equivalent"])
        self.assertEqual((area, depth), (2, 2))

    def test_all_move_types_preserve_truth_and_depth(self):
        rng = random.Random(1)
        seen = set()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "g.aig"
            for _ in range(20):
                values = [rng.randrange(4) for _ in range(16)]
                truth = b"".join(bytes(48 + ((v >> i) & 1) for v in reversed(values)) + b"\n" for i in range(2))
                bdd(4, 2, values, path)
                for mode in ("delete", "greedy", "neutral", "walk"):
                    g = path.read_bytes()
                    for _ in range(10):
                        w = Window(g)
                        move = w.search(self.cfg, rng, mode, float("inf"), Counter(), cpu_pairs)
                        if not move:
                            break
                        (g, area, depth), op = move
                        seen.add(op)
                        self.assertLessEqual(depth, w.depth)
                        if mode in ("delete", "greedy"):
                            self.assertLess(area, len(w.order))
                        if mode == "neutral":
                            self.assertLessEqual(area, len(w.order))
                        verdict = verify(g, truth)
                        self.assertTrue(verdict["equivalent"])
                        self.assertEqual((area, depth), (verdict["ands"], verdict["depth"]))
        self.assertEqual(seen, {"delete", "shrink", "neutral", "grow"})

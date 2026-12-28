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
from harness.relay_guest import abc_workers, gain, keep, runs_abc, spread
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

    def test_late_relay_stages_can_use_fewer_abc_workers(self):
        self.assertEqual(abc_workers({"abc_workers": 3}, 500), 3)
        cfg = {"abc_workers": 3, "abc_late": {"cpu_seconds": 150, "workers": 0}}
        self.assertEqual([abc_workers(cfg, used) for used in (0, 149, 150, 300)], [3, 3, 0, 0])

    def test_abc_workers_turn_to_resynthesis_after_the_quota(self):
        quota = {"flows": 100, "workers": 1}
        self.assertEqual([runs_abc(i, 3, None, 10**6) for i in range(4)], [True, True, True, False])
        self.assertEqual([runs_abc(i, 3, quota, 99) for i in range(4)], [True, True, True, False])
        self.assertEqual([runs_abc(i, 3, quota, 100) for i in range(4)], [True, False, False, False])
        # The quota never adds workers.
        self.assertEqual([runs_abc(i, 0, quota, 100) for i in range(4)], [False] * 4)

    def test_spread_power_gives_shallow_points_a_larger_share(self):
        front = [(b"", 100, 4), (b"", 50, 8), (b"", 10, 20)]
        for power, shares in ((0, (600, 600)), (1, (800, 400)), (2, (960, 240))):
            spent = Counter()
            for _ in range(1200):
                spent[spread(front, 10, spent, power)[2]] += 1
            self.assertEqual(spent.total(), 1200)
            self.assertAlmostEqual(spent[4], shares[0], delta=2)
            self.assertAlmostEqual(spent[8], shares[1], delta=2)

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

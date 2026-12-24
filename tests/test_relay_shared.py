"""Run with AIG_RELAY_LIBRARY set to this revision's batch-built .so."""

from collections import Counter
import os
import random
import time
import unittest

from bench.verify import verify
from harness.relay_escape import Alternatives
from harness.relay_logic import Window, encode
from harness.relay_native import Native


CFG = dict(targets=16, divisors=64, joint_windows=16, joint_literals=6,
           outer_literals=4, seed_bits=30,
           shared_window=dict(probability=1, windows=16, sides=5, gain_checks=1))


@unittest.skipUnless(os.getenv("AIG_RELAY_LIBRARY"), "requires native build")
class SharedTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.native = Native(os.environ["AIG_RELAY_LIBRARY"])

    def test_common_product(self):
        # (ab)c and (ad)c both use a newly synthesized ac.
        graph = encode([1, 2, 3, 4], [14, 16],
                       {5: (2, 4), 6: (2, 8), 7: (10, 6), 8: (12, 6)})[0]
        w = Window(graph)
        truth = "".join(f"{w.read(x):016b}\n" for x in w.outputs).encode()
        counts = Counter()
        hits = 0
        for seed in range(20):
            move = self.native.step(graph, CFG, random.Random(seed), time.monotonic()+2, counts, True)
            if move and move[1] == "wide_shrink":
                (new, area, depth), _ = move
                self.assertTrue(verify(new, truth)["equivalent"])
                self.assertEqual((area, depth), (3, 2))
                self.assertTrue(counts["wide_3"])
                hits += 1
        self.assertGreater(hits, 2)

    def test_random_shared_walks(self):
        counts = Counter()
        rng = random.Random(4)
        for slack in (0, 2):
            cfg = dict(CFG, alternatives=dict(depth_slack=slack),
                       shared_window=dict(CFG["shared_window"], gain_checks=1+slack))
            for _ in range(200):
                gates = {k: (rng.randrange(2, 2*k), rng.randrange(2, 2*k)) for k in range(7, 31)}
                graph, _, depth = encode([1, 2, 3, 4, 5, 6], [60, 59, 56], gates)
                w = Window(graph)
                truth = "".join(f"{w.read(x):064b}\n" for x in w.outputs).encode()
                for _ in range(8):
                    move = self.native.step(graph, cfg, rng, time.monotonic()+2, counts, True)
                    if not move:
                        break
                    (graph, area, new_depth), op = move
                    verdict = verify(graph, truth)
                    self.assertTrue(verdict["equivalent"], op)
                    self.assertEqual((area, new_depth), (verdict["ands"], verdict["depth"]))
                    self.assertLessEqual(new_depth, depth + slack)
                    depth = new_depth
        self.assertGreater(counts["wide_tests"], 0)
        self.assertGreater(counts["wide_3"], 0)

    def test_archive_deduplicates_and_preserves_anchor(self):
        bank = Alternatives(dict(capacity=2, depth_slack=1, stagnation=2, resume_probability=1), self.native)
        stats = Counter()
        rng = random.Random(7)
        x = encode([1, 2, 3], [10], {4: (2, 4), 5: (8, 6)})
        y = encode([1, 2, 3], [10], {4: (4, 2), 5: (6, 8)})
        z = encode([1, 2, 3], [10], {4: (4, 6), 5: (2, 8)})
        bank.remember(x, 1, 1, stats)
        bank.remember(y, 1, 1, stats)
        self.assertEqual(len(bank.items), 1)
        self.assertEqual(bank.restart(z, rng, stats), (z, 2, 2))
        bank.misses = 2
        self.assertEqual(bank.restart(z, rng, stats), (x, 1, 1))
        bank.remember(z, 2, 2, stats)
        self.assertEqual(len(bank.items), 2)

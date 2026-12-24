from collections import Counter
import hashlib
from pathlib import Path
import random
import tempfile
import unittest

from bench.verify import verify
from harness.common import ROOT, dump, read
from harness.relay_batch import import_front
from harness.relay_front import envelope, scores
from harness.relay_guest import spread
from harness.relay_joint import search
from harness.relay_logic import Window, encode


class FrontTest(unittest.TestCase):
    def test_spread_skips_over_budget_and_visits_shallow_ties_first(self):
        front = [(b"a", 3, 9), (b"b", 4, 7), (b"c", 6, 5)]
        self.assertEqual(spread(front, 8, Counter()), front[2])
        spent = Counter({5: 3, 7: 1})
        self.assertEqual(spread(front, 8, spent), front[1])
        self.assertEqual(spread(front, 4, spent), front[2])

    def test_joint_repair_across_outputs(self):
        # u = x & y, v = x & ~y; both POs depend on ~(u | v).
        # For x=y=1, changing just u breaks the outputs, flipping both is safe.
        graph, _, _ = encode([1, 2, 3], [12, 14], {4: (2, 4), 5: (2, 5), 6: (9, 11), 7: (12, 6)})
        w = Window(graph)
        self.assertTrue((w.care(4) | w.care(5)) & ~w.care(4, 5))
        cfg = read(ROOT / "configs/baseline/relay/front-dev.json")
        (new, area, depth), op = search(w, cfg, random.Random(1), float("inf"), Counter())
        self.assertEqual(op, "joint_shrink")
        self.assertLess(area, len(w.order))
        self.assertLessEqual(depth, w.depth)
        truth = b"01010101\n01010000\n"
        self.assertTrue(verify(graph, truth)["equivalent"])
        self.assertTrue(verify(new, truth)["equivalent"])

    def test_random_reconvergent_windows(self):
        rng = random.Random(2)
        cfg = read(ROOT / "configs/baseline/relay/front-dev.json")
        moves = Counter()
        for _ in range(100):
            gates = {i: (rng.randrange(2, 2*i), rng.randrange(2, 2*i)) for i in range(5, 25)}
            graph, _, _ = encode([1, 2, 3, 4], [48, 46, 45], gates)
            w = Window(graph)
            truth = "".join(f"{w.read(x):016b}\n" for x in w.outputs).encode()
            move = search(w, cfg, rng, float("inf"), Counter())
            if move:
                (new, size, depth), op = move
                moves[op] += 1
                verdict = verify(new, truth)
                self.assertTrue(verdict["equivalent"])
                self.assertEqual((size, depth), (verdict["ands"], verdict["depth"]))
                self.assertLessEqual(depth, w.depth)
                self.assertLessEqual(size, len(w.order))
        self.assertGreater(moves["joint_shrink"], 0)

    def test_import_rechecks_digest_and_function(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)
            (source / "graphs").mkdir()
            data, area, depth = encode([1, 2], [6], {3: (2, 4)})
            name = hashlib.sha256(data).hexdigest() + ".aig"
            graph = source / "graphs" / name
            graph.write_bytes(data)
            case = dict(inputs=2, outputs=1, depth=2)
            row = dict(ands=area, depth=depth, file=name)
            dump(source / "baseline.json", dict(status="complete", case=case,
                 config=dict(checkpoints_cpu_seconds=[1]), checkpoints=[dict(budget=1, front=[row])]))
            import_front(source, source / "starts", b"1000\n", case)
            self.assertEqual((source / "starts" / name).read_bytes(), data)
            with self.assertRaises(ValueError):
                import_front(source, source / "wrong", b"0111\n", case)
            graph.write_bytes(data + b"c\n")
            with self.assertRaises(ValueError):
                import_front(source, source / "changed", b"1000\n", case)

    def test_score_uses_fixed_source_caps_and_does_not_drop_infeasible_seeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "starts").mkdir()
            initial = [dict(ands=5, depth=3, equivalent=True)]
            dump(folder / "starts/starts.json", initial)
            self.assertEqual(envelope(initial, 4), [None, None, None, 5, 5])
            for seed in (1, 2, 3):
                path = folder / f"joint-{seed}"
                path.mkdir()
                front = initial + [dict(ands=4, depth=seed, equivalent=True)]
                dump(path / "run.json", dict(mode="joint", seed=seed, front=front))
            result = scores(folder, "case", "joint", [1, 2, 3], 4)
            self.assertEqual(result["gain"], [1, 1, 1])
            result = scores(folder, "case", "joint", [1, 2, 3], 2)
            self.assertEqual(result["qualified"], 2)
            self.assertIsNone(result["area"])
            self.assertIsNone(result["gain"])

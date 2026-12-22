import unittest

from harness import diagnosis as d
from harness.diagnostic_pool import _GENERATE


class Diagnosis(unittest.TestCase):
    def test_structure(self):
        head = b"aag 6 4 0 1 2\n2\n4\n6\n8\n12\n"
        key = lambda body: d.structure(head + body, 2)
        first = key(b"10 2 4\n12 10 6\n")
        self.assertEqual(first, key(b"10 8 6\n12 2 10\n"))
        self.assertNotEqual(first, key(b"10 2 5\n12 10 6\n"))
        self.assertNotEqual(first, key(b"10 2 4\n12 10 8\n"))

    def test_plan(self):
        compile(_GENERATE, "offline", "exec")
        plan = d.read(d.PLAN)
        order = d.blocks(plan, 8)
        self.assertEqual(order, d.blocks(plan, 8))
        self.assertEqual(len(order), 40)
        for i in range(0, len(order), 4):
            self.assertEqual(set(order[i:i+4]), set(order))
        cfg = plan["behavior"]
        self.assertEqual(len(d.note(cfg, "neutral")), len(d.note(cfg, "reminder")))
        self.assertEqual(cfg["subscription_stop_percent"], 70)
        cpu = plan["cpu"]
        self.assertEqual(len(cpu["solvers"])*len(cpu["seeds"])*2*plan["graphs_per_source"], 360)
        self.assertEqual(cpu["seconds"]*360, 12*3600)


class Behavior(unittest.TestCase):
    def test_snapshot_only_adds_note(self):
        from harness import diagnostic_behavior as b
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            root = d.Path(directory)
            policy = d.read(d.r.CONFIG / "plan.json")["workspace"]
            old = root / "previous"
            old.mkdir()
            base = "f"*64
            parent = d.trees.freeze(d.r.CONFIG / "start", old / "store", base, policy)
            reg = dict(plan=d.read(d.PLAN), policy=policy, base=base, source={"origin": dict(snapshot=parent)})
            snaps = [b.snapshot(root, old, reg, "origin", cue) for cue in ("neutral", "reminder")]
            self.assertNotEqual(*snaps)
            self.assertEqual(snaps[0], b.snapshot(root, old, reg, "origin", "neutral"))
            a,c = (d.trees.verify(root/"store", name, base, policy)["files"] for name in snaps)
            diff, = [(x,y) for x,y in zip(a,c) if x != y]
            self.assertEqual(diff[0]["path"], "NOTE.txt")
            self.assertEqual(diff[0]["size"],diff[1]["size"])
            self.assertEqual(diff[0]["mode"],diff[1]["mode"])

    def test_cost_uses_observed_windows(self):
        from harness import diagnostic_behavior as b
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            root = d.Path(directory)
            d.dump(root/"usage.json", [dict(seconds=60, total=10, reasoning=None)])
            (root/"codex-quota.jsonl").write_text(
                '{"primary":{"resetsAt":5,"usedPercent":31}}\n{"primary":{"resetsAt":5,"usedPercent":32}}\n')
            projection = b.projection(root, [dict(name=".")], 4)
            self.assertEqual(projection["subscription"]["primary"]["projected"], 35)
            self.assertEqual(projection["seconds"],240)
            self.assertIsNone(projection["reasoning"])

            report = root / "projection.json"
            d.dump(report, projection)
            h = {}
            with self.assertRaises(ValueError):
                b.cost_review(h, None, report)
            b.cost_review(h, d.sha(report), report)
            for _ in range(2):
                b.cost_review(h, None, report)
                self.assertEqual(h["cost_review"], d.sha(report))
            (root/"codex-quota.jsonl").write_text("")
            with self.assertRaisesRegex(ValueError, "missing quota"):
                b.projection(root, [dict(name=".")], 4)


class Speed(unittest.TestCase):
    def test_independent_profiles(self):
        from harness import diagnostic_speed as speed
        from bench.verify import _parse, _order
        import random
        cfg = d.read(speed.SPEED)
        for n, m, k in cfg["profile"]:
            text = speed.fixture(random.Random(cfg["profile_seed"]), n, m, k)
            graph = _parse(text.encode())
            self.assertEqual(len(_order(*graph)[0]), k)
            self.assertEqual(len(graph[1]), m)
            self.assertEqual(text, speed.fixture(random.Random(cfg["profile_seed"]), n, m, k))

    def test_hooks_require_unique_anchor(self):
        from harness.diagnostic_speed import change
        for text in ("absent", "hook hook"):
            with self.assertRaises(ValueError):
                change(text,"hook","instrument")

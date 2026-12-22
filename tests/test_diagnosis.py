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

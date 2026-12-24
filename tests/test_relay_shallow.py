import copy
from pathlib import Path
import random
import shutil
import subprocess
import tempfile
import unittest

from bench.verify import verify
from harness.common import ROOT, read
from harness.relay_logic import Window, encode
from harness.relay_shallow import check, search


@unittest.skipUnless(shutil.which("g++"), "needs g++")
class ShallowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cfg = read(ROOT / "configs/baseline/relay/screen-shallow.json") | {"jobs": 2}
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = Path(cls.tmp.name)
        cls.binary = cls.root / "engine"
        subprocess.run(["g++", *cls.cfg["shallow"]["flags"], "-Wall", "-Wextra", "-Werror",
                        str(ROOT / "harness/relay_shallow.cpp"), "-o", str(cls.binary)], check=True)

    def improve(self, name, graph, seconds=0.5):
        """Search from one graph and verify every returned circuit on the host."""
        path = self.root / f"{name}.aig"
        path.write_bytes(graph)
        window = Window(graph)
        bits = 1 << len(window.inputs)
        truth = "".join(f"{window.read(x):0{bits}b}\n" for x in window.outputs).encode()
        front = search(self.binary, self.root / name, self.cfg, 1, 64, [path], seconds, 60)
        self.assertTrue(front)
        for data, area, depth in front:
            verdict = verify(data, truth)
            self.assertTrue(verdict["equivalent"])
            self.assertEqual((verdict["ands"], verdict["depth"]), (area, depth))
        return {depth: area for _, area, depth in front}

    def test_chain_becomes_tree_without_extra_gates(self):
        gates = {9: (2, 4)}
        for i in range(3, 9):
            gates[7 + i] = (2 * (6 + i), 2 * i)
        front = self.improve("chain", encode(list(range(1, 9)), [2 * 15], gates)[0])
        self.assertEqual(front, {3: 7})

    def test_ripple_carry_trades_gates_for_depth(self):
        # Carry out of an 8-bit addition: c = g | p & c.
        inputs, gates, node = list(range(1, 17)), {}, 17
        carry = 0
        for i in range(8):
            a, b = 2 * inputs[i], 2 * inputs[8 + i]
            gates[node], gates[node + 1] = (a, b), (a ^ 1, b ^ 1)
            gates[node + 2] = (2 * (node + 1) + 1, carry) if carry else (a, b)
            gates[node + 3] = (2 * node + 1, 2 * (node + 2) + 1)
            carry = 2 * (node + 3) + 1
            node += 4
        graph, area, depth = encode(inputs, [carry], gates)
        front = self.improve("carry", graph, 3)
        self.assertLessEqual(min(front), depth // 2)
        self.assertLessEqual(front[max(front)], area)

    def test_random_graphs_keep_their_function(self):
        # Constants, repeated outputs and tables shorter and longer than one machine word.
        rng = random.Random(3)
        for case in range(16):
            n = rng.choice((2, 4, 6, 7, 9))
            gates = {i: (rng.randrange(2, 2 * i), rng.randrange(2, 2 * i)) for i in range(n + 1, n + 31)}
            top = 2 * (n + 30)
            graph, area, depth = encode(list(range(1, n + 1)), [top, top + 1, top - 3, 1, 3], gates)
            front = self.improve(f"random{case}", graph, 0.2)
            self.assertLessEqual(front[max(front)], area)

    def test_settings_are_checked(self):
        check(self.cfg)
        for change in (lambda s: s["search"].pop("reach"), lambda s: s["search"].update(extra=1),
                       lambda s: s["search"].update(growth=0), lambda s: s["search"].update(dive_probability=2),
                       lambda s: s.update(schedule=[["shallow", 0.5]]),
                       lambda s: s.update(schedule=[["relay", 0.5], ["shallow", 0.5], ["relay", 1]]),
                       lambda s: s["search"].update(stride=float("inf")), lambda s: s.update(schedule=[["shallow"]]),
                       lambda s: s.update(schedule=[["other", 1]])):
            cfg = copy.deepcopy(self.cfg)
            change(cfg["shallow"])
            with self.assertRaises((KeyError, ValueError)):
                check(cfg)
        for budget in ("cpu_seconds", "wall_seconds"):
            with self.assertRaises(ValueError):
                check({k: v for k, v in self.cfg.items() if k != budget})


if __name__ == "__main__":
    unittest.main()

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

# Rewrites !(T ^ D) & x2 to !T & x2 for random T. D is a small regular set of patterns, so old and new
# function differ in few, evenly spaced bits. Every table must still match the gate it belongs to.
REGULAR = r"""
#include "harness/relay_shallow.cpp"
#undef main
int main() {
    NI = 12, NO = 1, W = 64, LAST = ~0ull;
    mt19937 random(1);
    int checked = 0;
    for (int round = 0; round < 200; round++) {
        Net net;
        auto gate = [&](int x, int y) { net.a.push_back(x), net.b.push_back(y); return 2 * (NI + net.area()); };
        int d = gate(12 ^ 1, 14 ^ 1) ^ 1;  // input 6 or 7
        for (int x : {2, 4, 6, 8, 10, 22, 18 ^ 1, 20 ^ 1, 24 ^ 1}) d = gate(d, x);
        int t = 2;
        for (int i = 0; i < 40; i++) {
            int x = 2 + random() % 24;
            int p = gate(t, x) ^ 1, q = gate(t ^ 1, x ^ 1) ^ 1;
            t = gate(p, q) ^ (random() & 1);  // exclusive or
            if (random() % 3 == 0) t = gate(t, 2 + random() % 24) ^ 1;
        }
        int change = gate(gate(t, d ^ 1) ^ 1, gate(t ^ 1, d) ^ 1);
        net.outs = {gate(change, 4)};
        Engine e(round, net);
        Net only = net;
        only.outs = {d};
        Engine other(round, only);
        int at = -1;
        for (int k = NI + 1; k < e.g.size(); k++)
            if (!memcmp(e.tab(e.g, k), other.tab(other.g, other.g.outs[0] >> 1), W * 8)) at = k;
        if (at < 0) continue;
        checked++;
        Graph h = e.rewrite(at, Move());
        for (int k = NI + 1; k < h.size(); k++) for (size_t w = 0; w < W; w++) {
            u64 p = e.tab(h, h.a[k] >> 1)[w] ^ (h.a[k] & 1 ? LAST : 0), q = e.tab(h, h.b[k] >> 1)[w] ^ (h.b[k] & 1 ? LAST : 0);
            if (e.tab(h, k)[w] != (p & q)) return 1;
        }
    }
    return checked < 50 ? 2 : 0;
}
"""


# Shakes random graphs, which may rebuild gates at any cost, and compares every output table.
SHAKE = r"""
#include "harness/relay_shallow.cpp"
#undef main
int main(int n, char **arg) {
    for (int i = 1; i < n; i++) P[string(arg[i], strchr(arg[i], '='))] = atof(strchr(arg[i], '=') + 1);
    NI = 9, NO = 3, W = 8, LAST = ~0ull;
    mt19937 random(1);
    int changed = 0, worse = 0;
    for (int round = 0; round < 100; round++) {
        Net net;
        for (int i = NI + 1; i <= NI + 60; i++) net.a.push_back(2 + random() % (2 * i - 2)), net.b.push_back(2 + random() % (2 * i - 2));
        for (int i = 0; i < NO; i++) net.outs.push_back(2 * (NI + 60 - i) + (i & 1));
        Engine e(round, net), old(round, net);
        e.shake(3);
        changed += e.g.a != old.g.a || e.g.b != old.g.b;
        worse += e.g.depth() > old.g.depth() || e.g.area() > old.g.area();
        for (int i = 0; i < NO; i++) for (size_t w = 0; w < W; w++) {
            int x = e.g.outs[i], y = old.g.outs[i];
            if ((e.tab(e.g, x >> 1)[w] ^ (x & 1 ? LAST : 0)) != (old.tab(old.g, y >> 1)[w] ^ (y & 1 ? LAST : 0))) return 1;
        }
    }
    return changed < 50 || worse < 10 ? 2 : 0;
}
"""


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

    def run_source(self, name, text, **settings):
        """Compile a program that includes the engine and expect exit code 0."""
        source, binary = self.root / f"{name}.cpp", self.root / name
        source.write_text(text)
        subprocess.run(["g++", "-std=c++17", "-O2", "-pthread", "-Dmain=engine_main", "-I", str(ROOT),
                        str(source), "-o", str(binary)], check=True)
        self.assertEqual(subprocess.run([str(binary), *(f"{k}={v}" for k, v in settings.items())]).returncode, 0)

    def test_tables_match_gates_after_a_regular_change(self):
        self.run_source("regular", REGULAR)

    def test_shake_changes_structure_but_not_function(self):
        self.run_source("shake", SHAKE, **self.cfg["shallow"]["search"])

    def test_settings_are_checked(self):
        check(self.cfg)
        for change in (lambda s: s["search"].pop("reach"), lambda s: s["search"].update(extra=1),
                       lambda s: s["search"].update(growth=0), lambda s: s["search"].update(dive_probability=2),
                       lambda s: s["search"].update(cut_sample=0), lambda s: s["search"].update(depth_memory=-1),
                       lambda s: s["search"].update(retries=-1), lambda s: s["search"].update(retry_walk=0.5),
                       lambda s: s.update(schedule=[["shallow", 0.5]]),
                       lambda s: s.update(schedule=[["relay", 0.5], ["shallow", 0.5], ["relay", 1]]),
                       lambda s: s["search"].update(stride=float("inf")), lambda s: s.update(schedule=[["shallow"]]),
                       lambda s: s.update(schedule=[["other", 1]])):
            cfg = copy.deepcopy(self.cfg)
            change(cfg["shallow"])
            with self.assertRaises((KeyError, ValueError)):
                check(cfg)
        older = copy.deepcopy(self.cfg)
        for key in ("cut_sample", "depth_memory", "retries", "retry_moves", "retry_walk"):
            del older["shallow"]["search"][key]
        check(older)
        for budget in ("cpu_seconds", "wall_seconds"):
            with self.assertRaises(ValueError):
                check({k: v for k, v in self.cfg.items() if k != budget})


if __name__ == "__main__":
    unittest.main()

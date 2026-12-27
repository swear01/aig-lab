"""Differential tests. Point AIG_RELAY_LIBRARY at the batch-built shared library."""

from collections import Counter
import ctypes as C
import os
from pathlib import Path
import random
import shutil
import subprocess
import tempfile
import time
import unittest

from bench.verify import verify
from harness.relay_abc import Session
from harness.relay_joint import root_pairs
from harness.relay_logic import Window, encode
from harness.relay_native import Native, check_walk


def circuits(rng, sizes=(2, 3, 5, 6, 7, 8, 10, 12), count=25):
    for n in sizes:
        for _ in range(count):
            inputs = list(range(1, n+1))
            gates = {k: (rng.randrange(2*k), rng.randrange(2*k)) for k in range(n+1, n+31)}
            graph = encode(inputs, [2*(n+30), 2*(n+29)+1, 2*(n+28)], gates)[0]
            yield graph


class SettingsTest(unittest.TestCase):
    def test_walk_settings_are_checked(self):
        own = dict(growth=0, divisors=9, factors=9, outer=0, checks=1, selectors=0,
                   uphill=0, seconds=0.5)
        check_walk(dict(native_flags=[], walk=own))
        for change in (dict(checks=0), dict(growth=True), dict(uphill=2), dict(seconds=0), dict(extra=1), dict(outer=-1)):
            with self.assertRaises(ValueError):
                check_walk(dict(native_flags=[], walk=own | change))
        with self.assertRaises(ValueError):
            check_walk(dict(walk=own))


@unittest.skipUnless(os.getenv("AIG_RELAY_LIBRARY"), "requires pinned image build")
class NativeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.backend = Native(os.environ["AIG_RELAY_LIBRARY"])

    def test_care_depth_and_factor_pairs(self):
        rng = random.Random(7)
        legal = Counter()
        for graph in circuits(rng):
            w = Window(graph)
            nodes = [(k, 0) for k in w.order] + root_pairs(w, len(w.order))
            for u, v in rng.sample(nodes, min(len(nodes), 20)):
                care = w.care(u, v) if v else w.care(u)
                x, y = (rng.randrange(2*len(w.tables)) for _ in range(2))
                cap = rng.randrange(w.depth + 1)
                if not care:
                    x = 0
                out = (C.c_uint64 * ((w.mask.bit_length()+63)//64))()
                ok = self.backend.lib.probe(graph, len(graph), u, v, x, y, cap, out, len(out))
                self.assertEqual(int.from_bytes(bytes(out), "little") & w.mask, care)
                expected = (w.level[x//2] <= cap and w.level[y//2] <= cap
                            and (w.read(x) & w.read(y)) == care)
                self.assertEqual(ok, int(expected))
                legal[ok] += 1
        self.assertTrue(legal[0] and legal[1])

    def test_repeated_rewrites(self):
        rng = random.Random(3)
        counts = Counter()
        cfg = dict(targets=32, divisors=64, joint_windows=16, joint_literals=8,
                   outer_literals=4, seed_bits=30)
        for graph in circuits(rng):
            w = Window(graph)
            truth = "".join(f"{w.read(x):0{1 << len(w.inputs)}b}\n" for x in w.outputs).encode()
            for _ in range(12):
                move = self.backend.step(graph, cfg, rng, time.monotonic()+10, counts, True)
                if not move:
                    break
                (graph, area, depth), op = move
                counts[op] += 1
                verdict = verify(graph, truth)
                self.assertTrue(verdict["equivalent"])
                self.assertEqual((area, depth), (verdict["ands"], verdict["depth"]))
                self.assertLessEqual(depth, w.depth)
                w = Window(graph)
        for k in ("targets", "windows", "pairs", "delete", "shrink", "joint_shrink"):
            self.assertGreater(counts[k], 0)

    def walk_window(self, graph):
        """The graph with the gates in the order of the walk, so that both sides number them alike."""
        inputs, outputs = len(Window(graph).inputs), len(Window(graph).outputs)
        words = ((1 << inputs) + 63) // 64
        out = (C.c_uint64 * (outputs + 40 * (2 + words)))()
        area = self.backend.lib.walk_care(graph, len(graph), out, len(out))
        self.assertGreaterEqual(area, 0)
        data = f"aig {inputs + area} {inputs} 0 {outputs} {area}\n".encode()
        data += b"".join(b"%d\n" % x for x in out[:outputs])
        for i in range(area):
            a, b = sorted(out[outputs + 2 * i:outputs + 2 * i + 2], reverse=True)
            for delta in (2 * (inputs + 1 + i) - a, a - b):
                data += bytes([delta] if delta < 128 else [delta & 127 | 128, delta >> 7])
        cares = out[outputs + 2 * area:outputs + area * (2 + words)]
        return graph, Window(data), [int.from_bytes(bytes((C.c_uint64 * words)(*cares[i * words:(i + 1) * words])),
                                                    "little") for i in range(area)]

    def test_walk_pairs_are_complete(self):
        # Fewer than 13 inputs, so that the sample is the complete table.
        found = 0
        for graph in circuits(random.Random(17), (3, 6, 8), 100):
            graph, w, _ = self.walk_window(graph)
            for i in range(len(w.gates)):
                k = len(w.inputs) + 1 + i
                care, table = w.care(k), w.tables[k]
                on, off = care & table, care & ~table
                literals = range(2, 2 * k)
                for conjunction in (True, False):
                    # A conjunction covers the on set and avoids the off set; a disjunction is its dual.
                    if conjunction:
                        rows = {x: off & w.read(x) for x in literals if not on & ~w.read(x)}
                    else:
                        rows = {x: on & ~w.read(x) for x in literals if not off & w.read(x)}
                    expected = {(y, x) for x in rows for y in rows if y < x and not rows[x] & rows[y]}
                    out = (C.c_uint32 * 20000)()
                    size = self.backend.lib.walk_pairs(graph, len(graph), k, conjunction, out, len(out))
                    self.assertGreaterEqual(size, 0)
                    self.assertEqual({tuple(sorted(out[j:j + 2])) for j in range(0, size, 2)}, expected)
                    found += len(expected)
        self.assertGreater(found, 1000)

    def test_walk_observability(self):
        for graph in circuits(random.Random(11)):
            _, w, cares = self.walk_window(graph)
            for i, care in enumerate(cares):
                self.assertEqual(care & w.mask, w.care(len(w.inputs) + 1 + i))

    def test_walk_keeps_function_and_depth(self):
        rng = random.Random(5)
        counts = Counter()
        own = dict(growth=2, divisors=40, factors=100, outer=4, checks=16, selectors=3,
                   uphill=0.1, seconds=60)
        shrunk = 0
        # Above 12 inputs the walk searches on sampled patterns and checks on all of them.
        for graph in [*circuits(rng), *circuits(rng, (13, 14), 40)]:
            w = Window(graph)
            truth = "".join(f"{w.read(x):0{1 << len(w.inputs)}b}\n" for x in w.outputs).encode()
            for _ in range(3):
                before = verify(graph, truth)
                (graph, area, depth), _ = self.backend.walk(graph, before["depth"], own, rng,
                                                            time.monotonic() + 60, counts, 200)
                after = verify(graph, truth)
                self.assertTrue(after["equivalent"])
                self.assertEqual((area, depth), (after["ands"], after["depth"]))
                self.assertLessEqual(depth, before["depth"])
                self.assertLessEqual(area, before["ands"])
                shrunk += area < before["ands"]
        self.assertGreater(shrunk, 100)
        self.assertGreater(counts["walk_taken"], counts["walk_gained"])
        self.assertGreater(counts["walk_refuted"], 0)


@unittest.skipUnless(shutil.which("abc") and shutil.which("stdbuf"), "requires ABC and stdbuf")
class SessionTest(unittest.TestCase):
    def test_child_dies_between_commands(self):
        session = Session(4)
        self.addCleanup(session.close)
        session.run("echo first", 5)
        child = session.process
        child.kill()
        child.wait()
        with self.assertRaises(subprocess.CalledProcessError):
            session.run("echo second", 5)
        self.assertTrue(child.stdout.closed)
        self.assertTrue(child.stdin.closed)
        session.run("echo restarted", 5)

    def test_reuse_and_recovery(self):
        session = Session(3)
        self.addCleanup(session.close)
        with tempfile.TemporaryDirectory() as directory:
            src = Path(directory) / "in.aig"
            out = Path(directory) / "out.aig"
            command = f"read_aiger {src}; strash; write_aiger {out}"
            for lit, truth in [(4, b"1000\n"), (5, b"0010\n")]:
                src.write_bytes(encode([1, 2], [6], {3: (2, lit)})[0])
                session.run(command, 5)
                self.assertTrue(verify(out.read_bytes(), truth)["equivalent"])
                out.unlink()
            with self.assertRaises(subprocess.TimeoutExpired):
                session.run(command, 0)
            session.run(command, 5)
            self.assertTrue(verify(out.read_bytes(), truth)["equivalent"])

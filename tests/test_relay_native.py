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
from harness.relay_native import Native


def circuits(rng):
    for n in (2, 3, 5, 6, 7, 8, 10, 12):
        for _ in range(25):
            inputs = list(range(1, n+1))
            gates = {k: (rng.randrange(2*k), rng.randrange(2*k)) for k in range(n+1, n+31)}
            graph = encode(inputs, [2*(n+30), 2*(n+29)+1, 2*(n+28)], gates)[0]
            yield graph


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

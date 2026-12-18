"""The in-image aigtools module agrees with the host verifier."""

import contextlib
import importlib.util
import io
import json
from pathlib import Path
import random
import tempfile
import unittest

from bench.verify import verify

spec = importlib.util.spec_from_file_location(
    "aigtools", Path(__file__).resolve().parents[1] / "harness/images/aigtools.py")
aigtools = importlib.util.module_from_spec(spec)
spec.loader.exec_module(aigtools)


def random_graph(rng, n, m, count):
    """An ASCII graph with shuffled IDs, dead gates and inverted fanins."""
    ids = rng.sample(range(1, n + count + 5), n + count)
    inputs, gates = ids[:n], ids[n:]
    lines, known = [], [0, *inputs]
    for var in gates:
        a, b = (2 * rng.choice(known) | rng.randrange(2) for _ in range(2))
        lines.append(f"{2 * var} {a} {b}")
        known.append(var)
    outputs = [2 * rng.choice(known) | rng.randrange(2) for _ in range(m)]
    text = (f"aag {n + count + 4} {n} 0 {m} {count}\n" + "".join(f"{2 * v}\n" for v in inputs)
            + "".join(f"{o}\n" for o in outputs) + "".join(f"{x}\n" for x in lines))
    return text.encode()


def evaluate(graph, x):
    """Packed output word on input x, gate by gate, independent of Aig.simulate."""
    values = {0: 0, **{var: (x >> i) & 1 for i, var in enumerate(graph.inputs)}}

    def lit(value):
        var = value >> 1
        if var not in values:
            a, b = graph.gates[var]
            values[var] = lit(a) & lit(b)
        return values[var] ^ (value & 1)

    return sum(lit(o) << i for i, o in enumerate(graph.outputs))


def truth_of(graph, n, m):
    """Truth rows the host expects: rightmost bit for input zero."""
    words = [graph.value(x) for x in range(1 << n)]
    return b"\n".join(bytes(48 + ((w >> i) & 1) for w in reversed(words)) for i in range(m))


class AigtoolsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)

    def task(self, source, case):
        task = self.dir / "task"
        task.mkdir(exist_ok=True)
        (task / "function.py").write_text(source)
        (task / "case.json").write_text(json.dumps(case))
        return task

    def test_matches_host_verifier(self):
        rng = random.Random(7)
        for trial in range(40):
            n, m, count = rng.randrange(1, 9), rng.randrange(1, 5), rng.randrange(0, 40)
            data = random_graph(rng, n, m, count)
            graph = aigtools.Aig.parse(data)
            truth = truth_of(graph, n, m)
            host = verify(data, truth)
            self.assertEqual((graph.ands, graph.depth), (host["ands"], host["depth"]))
            for suffix in (".aig", ".aag"):
                path = self.dir / f"g{trial}{suffix}"
                graph.write(path)
                again = path.read_bytes()
                self.assertEqual(verify(again, truth),
                                 dict(equivalent=True, ands=host["ands"], depth=host["depth"],
                                      counterexample=None))

    def test_simulate_any_range(self):
        identity = aigtools.Aig.parse(b"aag 1 1 0 1 0\n2\n2\n")
        self.assertEqual(identity.simulate(1, 2), [1])
        self.assertEqual(identity.simulate(0, 3), [2])
        rng = random.Random(11)
        for _ in range(30):
            n, m = rng.randrange(1, 9), rng.randrange(1, 4)
            graph = aigtools.Aig.parse(random_graph(rng, n, m, rng.randrange(0, 30)))
            width = 1 << n
            start, block = rng.randrange(0, 2 * width), rng.randrange(1, 2 * width)
            words = [evaluate(graph, x % width) for x in range(start, start + block)]
            expected = [sum(((w >> i) & 1) << k for k, w in enumerate(words)) for i in range(m)]
            self.assertEqual(graph.simulate(start, block), expected)

    def test_value_matches_host_truth(self):
        rng = random.Random(5)
        data = random_graph(rng, 5, 2, 20)
        graph = aigtools.Aig.parse(data)
        truth = verify(data, truth_of(graph, 5, 2))
        self.assertTrue(truth["equivalent"])
        for x in range(32):
            self.assertEqual(graph.value(x), evaluate(graph, x))

    def test_check_against_function(self):
        and_graph = b"aag 3 2 0 1 1\n2\n4\n6\n6 2 4\n"
        task = self.task("def f(a, b): return a & b\n", {"inputs": 2, "outputs": 1, "depth": 1,
                                                          "fields": [1, 1]})
        self.assertEqual(aigtools.Aig.parse(and_graph).check(task),
                         dict(equivalent=True, ands=1, depth=1, counterexample=None))
        wrong = aigtools.Aig.parse(b"aag 3 2 0 1 1\n2\n4\n7\n6 2 4\n").check(task)
        self.assertEqual((wrong["equivalent"], wrong["counterexample"]), (False, 0))
        self.assertEqual((wrong["expected"], wrong["got"]), (0, 1))

    def test_depth_hint(self):
        task = self.task("def f(a, b): return a & b\n", {"inputs": 2, "outputs": 1, "depth": 1,
                                                          "fields": [1, 1]})
        deeper = aigtools.Aig.parse(b"aag 4 2 0 1 2\n2\n4\n8\n6 2 4\n8 6 4\n").check(task)
        self.assertEqual((deeper["equivalent"], deeper["depth"], deeper["depth_limit"]), (True, 2, 1))
        self.assertIn("rewrite -d --rounds 0, then kick3 --max-depth 1", deeper["hint"])
        within = self.task("def f(a, b): return a & b\n", {"inputs": 2, "outputs": 1, "depth": 2,
                                                            "fields": [1, 1]})
        self.assertNotIn("hint", aigtools.Aig.parse(b"aag 4 2 0 1 2\n2\n4\n8\n6 2 4\n8 6 4\n").check(within))

    def test_full_width_packed_input(self):
        data = b"aig 17 16 0 1 1\n34\n" + bytes([2, 30])
        task = self.task("def f(x): return (x >> 15) & x & 1\n",
                         {"inputs": 16, "outputs": 1, "depth": 1})
        self.assertTrue(aigtools.Aig.parse(data).check(task)["equivalent"])
        task = self.task("def f(x): return int(x == 65535) ^ 1\n",
                         {"inputs": 16, "outputs": 1, "depth": 1})
        self.assertEqual(aigtools.Aig.parse(data).check(task)["counterexample"], 0)

    def test_symbols_comments_and_errors(self):
        graph = aigtools.Aig.parse(b"aag 7 2 0 3 3\n4\n2\n8\n9\n6\n"
                                   b"8 6 4\n6 4 3\n14 2 4\ni0 x\no1 inv\nc\nnotes\n")
        self.assertEqual((graph.ands, graph.depth), (2, 2))
        for data in (b"aig 1 0 1 1 0\n0\n0\n", b"aag 2 0 0 1 2\n2\n2 4 0\n4 2 0\n"):
            with self.assertRaises(ValueError):
                aigtools.Aig.parse(data)

    def test_convert(self):
        source, target = self.dir / "in.aag", self.dir / "out.aig"
        source.write_bytes(b"aag 7 2 0 3 3\n4\n2\n8\n9\n6\n8 6 4\n6 4 3\n14 2 4\ni0 x\nc\nnote\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(aigtools.main(["--convert", str(source), str(target)]), 0)
            self.assertEqual(aigtools.main(["--convert", str(self.dir / "missing.aag"), str(target)]), 1)
        self.assertEqual(json.loads(out.getvalue().splitlines()[0]), dict(path=str(target), ands=2, depth=2))
        self.assertTrue(target.read_bytes().startswith(b"aig 4 2 0 3 2\n"))
        truth = truth_of(aigtools.Aig.parse(source.read_bytes()), 2, 3)
        self.assertTrue(verify(target.read_bytes(), truth)["equivalent"])
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(aigtools.main(["--convert", str(source)]), 2)

    def test_command_line(self):
        task = self.task("def f(a, b): return a & b\n", {"inputs": 2, "outputs": 1, "depth": 1,
                                                          "fields": [1, 1]})
        good, bad = self.dir / "good.aag", self.dir / "bad.aag"
        good.write_bytes(b"aag 3 2 0 1 1\n2\n4\n6\n6 2 4\n")
        bad.write_bytes(b"aag 1 0 0 1 1\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(aigtools.main(["--task", str(task), str(good)]), 0)
            self.assertEqual(aigtools.main(["--task", str(task), str(good), str(bad)]), 1)
        first, *_, last = map(json.loads, out.getvalue().splitlines())
        self.assertTrue(first["equivalent"])
        self.assertIn("error", last)


if __name__ == "__main__":
    unittest.main()

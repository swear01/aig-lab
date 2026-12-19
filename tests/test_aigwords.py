"""aigwords components match Python arithmetic on every input of small widths."""

import contextlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

IMAGES = Path(__file__).resolve().parents[1] / "harness/images"


def load(name):
    spec = importlib.util.spec_from_file_location(name, IMAGES / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


aigtools = load("aigtools")
aigwords = load("aigwords")
Builder = aigwords.Builder

PAIRS = ((1, 1), (2, 2), (3, 3), (4, 4), (5, 5), (7, 7))
PRODUCTS = ((1, 1), (1, 4), (4, 1), (2, 3), (4, 4), (5, 3), (5, 5), (6, 6))


def signed(value, width):
    return value - (1 << width) if value >> (width - 1) else value


def pack(parts):
    """Pack (value, width) pairs, first pair in the low bits."""
    word = shift = 0
    for value, width in parts:
        word |= (value % (1 << width)) << shift
        shift += width
    return word


class ComponentTest(unittest.TestCase):
    def verify(self, widths, build, expected):
        """build(builder) returns outputs; expected(*values) returns (value, width) pairs."""
        builder = Builder(*widths)
        builder.output(*build(builder))
        graph = builder.aig()
        total = 1 << sum(widths)
        rows = graph.simulate(0, total)
        for x in range(total):
            values, rest = [], x
            for width in widths:
                values.append(rest % (1 << width))
                rest >>= width
            parts = expected(*values)
            self.assertEqual(len(rows), sum(width for _, width in parts))
            got = sum(((row >> x) & 1) << i for i, row in enumerate(rows))
            self.assertEqual(got, pack(parts), f"widths {widths} inputs {values}")
        return graph

    def test_adders_and_subtractors(self):
        for arch in aigwords.ADDERS:
            for n in range(1, 8):
                with self.subTest(arch=arch, n=n):
                    self.verify((n, n, 1), lambda b: b.add(b.words[0], b.words[1], b.words[2][0], arch),
                                lambda x, y, c: [(x + y + c, n), ((x + y + c) >> n, 1)])
                    self.verify((n, n), lambda b: b.sub(*b.words, arch=arch),
                                lambda x, y: [(x - y, n), (int(x < y), 1)])

    def test_comparators_minimum_and_maximum(self):
        for n, _ in PAIRS:
            for sign in (False, True):
                read = (lambda v: signed(v, n)) if sign else (lambda v: v)
                for arch in aigwords.COMPARATORS:
                    with self.subTest(n=n, signed=sign, arch=arch):
                        self.verify((n, n), lambda b: [b.equal(*b.words), b.less(*b.words, sign, arch)],
                                    lambda x, y: [(int(x == y), 1), (int(read(x) < read(y)), 1)])
                        self.verify((n, n), lambda b: [b.min_(*b.words, sign, arch), b.max_(*b.words, sign, arch)],
                                    lambda x, y: [(min(read(x), read(y)), n), (max(read(x), read(y)), n)])

    def test_absolute_value_and_difference(self):
        for arch in aigwords.ADDERS:
            for n, _ in PAIRS:
                with self.subTest(arch=arch, n=n):
                    self.verify((n,), lambda b: [b.abs_(b.words[0], arch)],
                                lambda x: [(abs(signed(x, n)), n)])
                    self.verify((n, n), lambda b: [b.absdiff(*b.words, False, arch), b.absdiff(*b.words, True, arch)],
                                lambda x, y: [(abs(x - y), n), (abs(signed(x, n) - signed(y, n)), n)])

    def test_multipliers(self):
        for arch in aigwords.MULTIPLIERS:
            for n, m in PRODUCTS:
                for adder in ("ripple", "sklansky"):
                    with self.subTest(arch=arch, n=n, m=m, adder=adder):
                        self.verify((n, m), lambda b: [b.mul(*b.words, False, arch, adder)],
                                    lambda x, y: [(x * y, n + m)])
                        self.verify((n, m), lambda b: [b.mul(*b.words, True, arch, adder)],
                                    lambda x, y: [(signed(x, n) * signed(y, m), n + m)])

    def test_multi_operand_sum(self):
        for arch in aigwords.MULTIPLIERS:
            with self.subTest(arch=arch):
                self.verify((3,) * 5, lambda b: [b.add_many(b.words, 5, arch), b.add_many(b.words, 6, arch, signed=True)],
                            lambda *v: [(sum(v), 5), (sum(signed(x, 3) for x in v), 6)])

    def test_popcount(self):
        for arch in aigwords.COUNTERS:
            for n in range(1, 12):
                with self.subTest(arch=arch, n=n):
                    self.verify((n,), lambda b: [b.popcount(b.words[0], arch)],
                                lambda x: [(bin(x).count("1"), n.bit_length())])

    def test_priority_encoder(self):
        for n in range(1, 11):
            size = max(1, (n - 1).bit_length())
            for lowest in (False, True):
                with self.subTest(n=n, lowest=lowest):
                    def expected(x):
                        ones = [i for i in range(n) if x >> i & 1]
                        return [((min(ones) if lowest else max(ones)) if ones else 0, size), (int(bool(ones)), 1)]
                    self.verify((n,), lambda b: b.priority(b.words[0], lowest), expected)

    def test_shifters(self):
        for n in (1, 2, 3, 5, 8):
            for k in (1, 3, 4):
                mask = (1 << n) - 1
                cases = {
                    (False, "zero"): lambda x, s: x << s,
                    (True, "zero"): lambda x, s: x >> s,
                    (True, "sign"): lambda x, s: signed(x, n) >> s,
                    (False, "rotate"): lambda x, s: (x << s % n) | (x >> (n - s % n)),
                    (True, "rotate"): lambda x, s: (x >> s % n) | (x << (n - s % n)),
                }
                for (right, fill), model in cases.items():
                    with self.subTest(n=n, k=k, right=right, fill=fill):
                        self.verify((n, k), lambda b: [b.shift(*b.words, right, fill)],
                                    lambda x, s: [(model(x, s) & mask, n)])

    def test_decoder_multiplexer_and_reductions(self):
        for k in (1, 2, 3):
            self.verify((k, 1), lambda b: b.decode(b.words[0], b.words[1][0]),
                        lambda s, e: [(e << s, 1 << k)])
        for count in (1, 3, 4):
            self.verify((2,) + (2,) * count, lambda b: [b.choose(b.words[0], b.words[1:])],
                        lambda s, *c: [(c[s] if s < len(c) else 0, 2)])
        self.verify((7,), lambda b: [b.all_(b.words[0]), b.any_(b.words[0]), b.parity(b.words[0])],
                    lambda x: [(int(x == 127), 1), (int(x > 0), 1), (bin(x).count("1") % 2, 1)])

    def test_builder_hashes_and_folds(self):
        builder = Builder(2)
        a, b = builder.words[0]
        self.assertEqual(builder.and_(a, b), builder.and_(b, a))
        self.assertEqual(
            [builder.and_(a, 0), builder.and_(a, 1), builder.and_(a, a), builder.and_(a, a ^ 1)], [0, a, a, 0])
        x, y = Builder(4, 4).words
        shared = Builder(4, 4)
        first = shared.add(*shared.words)
        size = len(shared._gates)
        self.assertEqual(shared.add(*shared.words), first)
        self.assertEqual(len(shared._gates), size)

    def test_architectures_trade_area_for_depth(self):
        graphs = {}
        for arch in aigwords.ADDERS:
            builder = Builder(8, 8)
            builder.output(*builder.add(*builder.words, arch=arch))
            graphs[arch] = builder.aig()
        for arch in aigwords.ADDERS[1:]:
            self.assertLess(graphs[arch].depth, graphs["ripple"].depth)
            self.assertGreater(graphs[arch].ands, graphs["ripple"].ands)

    def test_bad_arguments_are_rejected(self):
        builder = Builder(3, 2)
        x, y = builder.words
        for call in (lambda: builder.add(x, y), lambda: builder.add(x, x, arch="magic"),
                     lambda: builder.shift(x, y, fill="sign"), lambda: builder.choose(y, [x] * 5),
                     lambda: builder.popcount([]), lambda: builder.aig(), lambda: Builder(0)):
            with self.assertRaises(ValueError):
                call()

    def test_format_limits(self):
        wide, many = Builder(9, 8), Builder(9)
        wide.output(wide.words[0])
        many.output(many.decode(many.words[0]))
        for builder in (wide, many):
            with self.assertRaises(ValueError):
                builder.aig()
        select = Builder(17).words[0]
        for call in (lambda: many.decode(select), lambda: many.choose(select, [[0]])):
            with self.assertRaises(ValueError):
                call()

    def test_command_line(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "m.aig")
            for name in aigwords.OPERATIONS:
                widths = {"abs": "3", "popcount": "3", "priority": "3", "decode": "3",
                          "mux": "1,3,3", "shift": "4,2"}.get(name, "3,3")
                out = io.StringIO()
                with self.subTest(name=name), contextlib.redirect_stdout(out):
                    self.assertEqual(aigwords.main([name, path, "--widths", widths]), 0)
                    report = json.loads(out.getvalue())
                    graph = aigtools.Aig.read(path)
                    self.assertEqual((report["ands"], report["depth"]), (graph.ands, graph.depth))
            with contextlib.redirect_stderr(io.StringIO()):
                for argv in (["add", path, "--widths", "3,2"], ["sub", path, "--widths", "3"],
                             ["mul", path, "--widths", "3,3", "--arch", "magic"]):
                    self.assertEqual(aigwords.main(argv), 2)
                for argv in (["add", path, "--widths", "3,3", "--signed"], ["add", path],
                             ["add", path, "--widths", "a"]):
                    with self.assertRaises(SystemExit):
                        aigwords.main(argv)


if __name__ == "__main__":
    unittest.main()

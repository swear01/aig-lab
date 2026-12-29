"""Compiled functions match Python on every input, for every template choice."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from harness import flat, function_aig as fa, partition

ROOT = Path(__file__).resolve().parents[1]
CONFIG = json.loads((ROOT / "configs/baseline/function.json").read_text())
CHOICES = fa.STYLES | {"quotient_bits": (1, 2, 3, "1-2", "2-1"), "root_bits": (1, 2, 4, 8, "2-1", "1-3")}
BASE = {name: choices[0] for name, choices in CHOICES.items()}
KEEP_ALL = {"margin": 1000, "front": "joint", "affine": {"rank": 0, "tries": 0}, "symmetry": {"cells": 0, "shared_cells": 0},
            "flat": {"selects": 0, "tries": 0, "joint_tries": 0}, "overlay": {"passes": 0, "levels": 0},
            "partition": {"tries": 0, "splits": 0, "cells": 0, "share": 1, "powers": [], "size": 0}}

# name: (fields, outputs, source)
FUNCTIONS = {
    "arithmetic": ([4, 3], 9, "def f(a, b): return (3 * a - b * 5 + 40) & 511"),
    "signed product": ([4, 4], 9, "def f(a, b):\n a -= 8\n b -= 8\n return (a * b) & 511"),
    "mixed product": ([4, 3], 9, "def f(a, b): return ((a - 8) * b) & 511"),
    "square": ([6], 12, "def f(a): return a * a"),
    "signed square": ([5], 10, "def f(a):\n a -= 16\n return a * a"),
    "division": ([5, 3], 8, "def f(a, b): return (a // b) | (a % b) << 5 if b else 255"),
    "constant divisor": ([6], 8, "def f(a): return (a // 5) << 3 | a % 5"),
    "floor by power of two": ([5], 8, "def f(a):\n a -= 13\n return ((a // 4) & 31) << 3 | a % 8"),
    "divmod": ([4, 2], 8, "def f(a, b):\n q, r = divmod(a, b + 1)\n return q << 4 | r"),
    "square root": ([7], 4, "from math import isqrt\ndef f(a): return isqrt(a)"),
    "shifts": ([5, 2], 8, "def f(a, k): return ((a << k) ^ ((a - 9) >> k) ^ (1 << k)) & 255"),
    "logic": ([4, 4], 6, "def f(a, b): return (~a & b | (a - 5) ^ (b - 9)) & 63"),
    "comparisons": ([3, 3], 7, "def f(a, b):\n c = a - 4\n return ((a < b) | (a <= b) << 1 | (a > b) << 2"
                    " | (a >= b) << 3 | (c == b) << 4 | (c != b) << 5 | (c < b) << 6)"),
    "boolean": ([2, 2], 4, "def f(a, b): return (1 if a and not b else 0) | (2 if a > 2 or b == 1 else 0)"
                " | (4 if a and 1 and b else 0) | (8 if 0 or a else 0)"),
    "statements": ([5], 7, "def f(x):\n y = 3\n for i in range(5):\n  if i & 1:\n   continue\n"
                   "  if (x >> i) & 1:\n   t = y + i\n   if t & 2:\n    y = t ^ 5\n  elif x > 9:\n   y += 1\n"
                   " return y & 127"),
    "table": ([3], 6, "T = [3, 60, 7, 0, 33, 12, 9, 1]\ndef f(a): return T[a]"),
    "abs and negate": ([4], 6, "def f(a): return (abs(a - 6) + (-a)) & 63"),
    "narrow shift": ([2, 1], 8, "def f(a, k): return (8 >> (k + 1)) | ((a - 9) >> (k + 1) & 15) << 4"),
    "wide product": ([5, 4], 9, "def f(a, b): return a * b"),
    "wide signed product": ([5, 4], 9, "def f(a, b): return ((a - 16) * (b - 8)) & 511"),
    "signed by unsigned": ([4, 5], 9, "def f(a, b): return ((a - 8) * b) & 511"),
    "guarded division": ([4, 4], 5, "def f(a, b): return a // b if b else 31"),
    "derived shift": ([5, 3], 8, "def f(a, k):\n n = -k % 8\n return (a << n | a >> (8 - n)) & 255"),
    "shift by a quotient": ([4, 2], 8, "def f(a, k): return (a << 6 // k if k else a >> 3 - k) & 255"),
    "wide derived shift": ([3, 9], 3, "def f(a, k): return a >> (k ^ 5)"),
    "controlled swap": ([4, 1], 4, "def f(a, k):\n d = (a ^ a >> 1) & k\n return a ^ d * 3"),
    "disjoint sum": ([3, 2], 8, "def f(a, k): return sum((a >> i & 1) << (i ^ k) for i in range(3))"),
    "operand of and, or": ([3, 3], 6, "def f(a, b): return (a or b) | (a and b + 1 and a ^ b) << 3 & 56"),
    "elements of a list": ([2, 2, 2], 6, "def f(a, b, c):\n v = [a, b, [c]]\n w = v\n for i, j in ((0, 1), (0, 1)):\n"
                           "  if v[i] > v[j]:\n   w[i], v[j] = v[j], v[i]\n  elif c & 1:\n   v[2][0] += 1\n"
                           " return v[0] | v[1] << 2 | (v[2][0] & 3) << 4"),
    "early return": ([3, 3], 6, "def g(a, b):\n if a == 0:\n  return 5\n c = a + b\n if b > 3:\n  if a > 4:\n"
                     "   return c\n  c += 1\n else:\n  c ^= 2\n return c * 2 & 63\ndef f(a, b): return g(a, b) ^ g(b, a)"),
    "chained comparison": ([3, 3], 2, "def f(a, b): return (1 < a <= b < 6) | (a == b != 3) << 1"),
    "values within their range": ([3, 3], 8, "def f(a, b):\n if a < b:\n  a, b = b, a\n"
                                  " return (b << a - b & 63) + [3, 1, 4, 1, 5, 9, 2, 6][a - b]"),
    "constant": ([2], 3, "def f(a): return 5"),
}
CASES = ("ex259", "ex264", "ex269", "ex274", "ex279", "ex284", "ex289", "ex294", "ex299")


def python_values(fields, source):
    env = {}
    exec(source, env)
    values = []
    for x in range(1 << sum(fields)):
        args = []
        for width in fields:
            args.append(x & (1 << width) - 1)
            x >>= width
        values.append(env["f"](*args))
    return values


def rows(fields, outputs, source):
    values = python_values(fields, source)
    return "".join("".join(str(v >> bit & 1) for v in reversed(values)) + "\n" for bit in range(outputs)).encode()


class FunctionAigTest(unittest.TestCase):
    def write(self, directory, fields, outputs, source):
        case = Path(directory) / "case"
        case.mkdir()
        (case / "function.py").write_text(source)
        (case / "case.json").write_text(json.dumps(
            dict(inputs=sum(fields), outputs=outputs, depth=64, fields=fields)))
        return case

    def test_structural_starts(self):
        # Rotating the first lane may have ties even when the second lane has none.
        examples = [
            ("symmetry", "def f(x): return (x ^ ((x >> 2) | (x << 4))) & 21"),
            ("affine", "def f(x): return x ^ (((x ^ (x >> 3)) & 7) == 3)"),
        ]
        for option, source in examples:
            with self.subTest(option), tempfile.TemporaryDirectory() as directory:
                case = self.write(directory, [6], 6, source)
                cfg = KEEP_ALL | {key: [value] for key, value in BASE.items()} | {option: CONFIG[option]}
                cfg.update(plane=["trees", "shared"], outer=["late", "early"])
                result = fa.compile_case(case, rows([6], 6, source), cfg, Path(directory) / "out")
                styles = [s for r in result for s in r["styles"] if s.get("truth") == option]
                if option == "symmetry":
                    self.assertEqual({s["plane"] for s in styles}, {"trees", "shared", "blocks"})
                else:
                    self.assertTrue(any(s.get("select") == "prediction" for s in styles))
                self.assertIn(option, {s.get("truth") for r in result for s in r["styles"]})

    def test_structure_settings(self):
        for key in ("affine", "symmetry"):
            for value in ({}, {**CONFIG[key], "unknown": 1}, {k: -1 for k in CONFIG[key]}):
                with self.subTest(key), self.assertRaisesRegex(ValueError, key):
                    fa.styles(CONFIG | {key: value})

    def test_shared_cofactors(self):
        source = "def f(x, y): return x // y if y else 31"
        truth = rows([5, 5], 5, source)
        with tempfile.TemporaryDirectory() as directory:
            case = self.write(directory, [5, 5], 5, source)
            one = KEEP_ALL | {key: [value] for key, value in BASE.items()}
            records = fa.compile_case(case, truth, one, Path(directory) / "out")
            self.assertLessEqual(min(r["depth"] for r in records), 12)

    def test_rotation_orbits(self):
        # Nontrivial stabilizers (including ties) and two-bit rather than one-bit symmetry.
        source = "def f(a): return (a ^ ((a >> 2) | (a << 4))) & 21"
        truth = rows([6], 6, source)
        with tempfile.TemporaryDirectory() as directory:
            case = self.write(directory, [6], 6, source)
            spec = json.loads((case / "case.json").read_text())
            with mock.patch.object(fa.aigwords, "MAX_ANDS", 1):
                self.assertIsNone(fa.orbit_start(spec, truth))
            graph = fa.orbit_start(spec, truth.replace(b"\n", b"\r\n"))
            path = Path(directory) / "orbit.aig"
            graph.write(path)
            self.assertTrue(fa.verify(path.read_bytes(), truth)["equivalent"])
            self.assertIsNone(fa.orbit_start(spec, rows([6], 6, "def f(a): return a >> 1")))
            self.assertIsNone(fa.orbit_start(dict(inputs=6, outputs=1), rows([6], 1, source)))

    def test_orbit_only_when_templates_miss_limit(self):
        source = "def f(a): return a ^ ((a >> 1) | ((a & 1) << 4))"
        truth = rows([5], 5, source)
        with tempfile.TemporaryDirectory() as directory:
            case = self.write(directory, [5], 5, source)
            config = KEEP_ALL | {key: [value] for key, value in BASE.items()}
            with mock.patch.object(fa, "orbit_start", wraps=fa.orbit_start) as orbit:
                fa.compile_case(case, truth, config, Path(directory) / "a")
                orbit.assert_not_called()
                spec = json.loads((case / "case.json").read_text())
                spec["depth"] = 1
                (case / "case.json").write_text(json.dumps(spec))
                records = fa.compile_case(case, truth, config, Path(directory) / "b")
                orbit.assert_called_once_with(spec, truth)
                self.assertFalse(any({"truth": "orbit"} in r["styles"] for r in records))

    def test_every_template_matches_python(self):
        # Every pair of a choice and an adder, since the adder is part of most templates.
        for name, (fields, outputs, source) in FUNCTIONS.items():
            truth = rows(fields, outputs, source)
            for knob, choices in CHOICES.items():
                some = KEEP_ALL | {key: [value] for key, value in BASE.items()}
                some |= {"adder": list(fa.STYLES["adder"]), knob: list(choices)}
                with self.subTest(name, knob=knob), tempfile.TemporaryDirectory() as directory:
                    case = self.write(directory, fields, outputs, source)
                    records = fa.compile_case(case, truth, some, Path(directory) / "out")
                    self.assertTrue(records[0]["pareto"])

    def test_direct_multiples_match_python(self):
        # Every digit plan of division and roots, with and without a remainder.
        some = KEEP_ALL | {key: [value] for key, value in BASE.items()} | {
            "multiples": ["direct"], "adder": ["ripple", "timed0"], "comparator": list(CHOICES["comparator"]),
            "quotient_bits": list(CHOICES["quotient_bits"]), "root_bits": list(CHOICES["root_bits"])}
        functions = {name: FUNCTIONS[name] for name in ("division", "constant divisor", "divmod", "square root")} | {
            "quotient": ([6, 3], 6, "def f(a, b): return a // b if b else 63"),
            "root and remainder": ([8], 9, "from math import isqrt\ndef f(a):\n r = isqrt(a)\n return r | (a - r * r) << 4")}
        for name, (fields, outputs, source) in functions.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                case = self.write(directory, fields, outputs, source)
                self.assertTrue(fa.compile_case(case, rows(fields, outputs, source), some, Path(directory) / "out"))

    def test_calibration_cases_compile_and_repeat(self):
        for name in CASES:
            case = ROOT / "data/baseline" / name
            shape = json.loads((case / "case.json").read_text())
            source = (case / "function.py").read_text()
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                truth = rows([shape["inputs"]], shape["outputs"], source)
                one = KEEP_ALL | {key: [value] for key, value in BASE.items()}
                first = fa.compile_case(case, truth, one, Path(directory) / "a")
                self.assertEqual(first, fa.compile_case(case, truth, one, Path(directory) / "b"))

    def ands(self, source, fields, outputs, **style):
        return fa.build(source, dict(inputs=sum(fields), outputs=outputs, fields=fields), BASE | style).ands

    def test_inputs_that_belong_together_are_found(self):
        # a c and b d take few values, so each pair is one group although its bits are apart.
        source = "def f(a, b, c, d): return (a * c + 5) // (b * d + 1)"
        fields, outputs = [2, 2, 2, 2], 4
        values = python_values(fields, source)
        cells, left, right = partition.splits(values, 8, 200, 0)[0]
        self.assertEqual({tuple(left), tuple(right)}, {(0, 1, 4, 5), (2, 3, 6, 7)})
        self.assertEqual(cells, 49)
        some = KEEP_ALL | {key: [value] for key, value in BASE.items()} | {
            "plane": ["trees", "shared"], "outer": ["late", "early"],
            "partition": {"tries": 50, "splits": 2, "cells": 65536, "share": 1, "powers": [1, 0.3], "size": 1000}}
        with tempfile.TemporaryDirectory() as directory:
            case = self.write(directory, fields, outputs, source)
            records = fa.compile_case(case, rows(fields, outputs, source), some, Path(directory) / "out")
            used = {style.get("truth") for record in records for style in record["styles"]}
            self.assertLessEqual({"classes", "products"}, used)

    def test_select_inputs_are_found_and_give_shallow_starts(self):
        # b has few values and every quotient is ready before b selects one, so the depth is far below the divider's.
        source = "def f(a, b): return a // (b + 3) | a % (b + 3) << 7"
        fields, outputs = [7, 3], 11
        plain = KEEP_ALL | {key: [value] for key, value in BASE.items()}
        flat = {"selects": 5, "tries": 60, "joint_tries": 30}
        with tempfile.TemporaryDirectory() as directory:
            case, truth = self.write(directory, fields, outputs, source), rows(fields, outputs, source)
            old = fa.compile_case(case, truth, plain, Path(directory) / "old")
            new = fa.compile_case(case, truth, plain | {"flat": flat}, Path(directory) / "new")
            both = fa.compile_case(case, truth, plain | {"flat": flat, "overlay": {"passes": 2, "levels": 30}}, Path(directory) / "both")
        shared = [style["selects"] for r in new for style in r["styles"] if len(style.get("selects", ())) == 3]
        self.assertEqual([sorted(s) for s in shared], [[7, 8, 9]])
        def depth(records, truth):
            return min(r["depth"] for r in records if any(s.get("truth") == truth for s in r["styles"]))
        self.assertLess(depth(new, "flat"), depth(old, None) // 2)

        def least(records, depth):
            return min((r["ands"] for r in records if r["depth"] <= depth), default=float("inf"))
        depths = range(min(r["depth"] for r in new), 40)
        self.assertTrue(all(least(both, d) <= least(new, d) for d in depths))
        self.assertTrue(any(least(both, d) < least(new, d) for d in depths))

    def test_front_by_kind_keeps_the_best_starts_of_every_kind(self):
        fields, outputs, source = FUNCTIONS["divmod"]
        with tempfile.TemporaryDirectory() as directory:
            case, truth = self.write(directory, fields, outputs, source), rows(fields, outputs, source)
            every, joint, kind = (
                fa.compile_case(case, truth, CONFIG | {"margin": margin, "front": front}, Path(directory) / f"{margin}{front}")
                for margin, front in ((1000, "joint"), (0, "joint"), (0, "kind")))

        def by_kind(records):
            groups = {}
            for r in records:
                groups.setdefault(r["styles"][0].get("truth", "written"), []).append((r["ands"], r["depth"], r["pareto"]))
            return groups
        kept = by_kind(kind)
        self.assertLess(len(by_kind(joint)), len(kept))
        self.assertEqual(set(kept), set(by_kind(every)))
        for name, records in by_kind(every).items():
            best = {(a, d) for a, d, _ in records if not any((x < a and y <= d) or (x <= a and y < d) for x, y, _ in records)}
            self.assertEqual({(a, d) for a, d, pareto in kept[name] if pareto}, best)
        self.assertLessEqual({r["sha256"] for r in joint}, {r["sha256"] for r in kind})

    def test_flat_covers_every_function_of_four_inputs(self):
        for source in ("def f(a): return a * a & 7", "def f(a): return 0", "def f(a): return 7", "def f(a): return a >> 1"):
            values = python_values([4], source)
            for b, _ in flat.starts(values, 4, 3, {"selects": 3, "tries": 9, "joint_tries": 9}, lambda: fa.Builder(4)):
                got = [sum((b.table(o) >> x & 1) << k for k, o in enumerate(b.outputs)) for x in range(16)]
                self.assertEqual(got, values)

    def test_exchange_matches_python_and_is_small(self):
        sort = "def f(a, b, c):\n if a > b:\n  a, b = b, a\n if not b <= c:\n  b, c = c, b\n return a | b << 3 | c << 6"
        functions = {
            "swaps": ([3, 3, 3], 9, sort),
            "signed": ([4, 4], 8, "def f(a, b):\n a -= 8\n b -= 5\n return ((a if a <= b else b) & 15) | ((b if b > a else a) & 15) << 4"),
            "other branch": ([4, 4], 8, "def f(a, b): return (a if a >= b else b) | (b if a >= b else a ^ 1) << 4"),
            "comparison as a number": ([4, 4], 5, "def f(a, b): return (a if a < b else b) + (a < b) + (a >= b)"),
        }
        some = KEEP_ALL | {key: [value] for key, value in BASE.items()} | {"exchange": ["select", "together"]}
        for name, (fields, outputs, source) in functions.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                case = self.write(directory, fields, outputs, source)
                records = fa.compile_case(case, rows(fields, outputs, source), some, Path(directory) / "out")
                self.assertIn("together", {style.get("exchange") for r in records for style in r["styles"]})
        source = "def f(a, b): return (a if a < b else b) | (b if a < b else a) << 4"
        self.assertEqual(self.ands(source, [4, 4], 8, exchange="together"), 28)

    def test_config_must_be_an_object(self):
        for wrong in (None, [], "function"):
            with self.subTest(wrong), self.assertRaisesRegex(ValueError, "object"):
                fa.styles(wrong)

    def test_partition_settings_are_complete(self):
        for wrong in ({}, CONFIG["partition"] | {"tries": -1}, CONFIG["partition"] | {"powers": 1},
                      CONFIG["partition"] | {"powers": ["1"]}, CONFIG["partition"] | {"more": 1}):
            with self.subTest(wrong), self.assertRaisesRegex(ValueError, "partition"):
                fa.styles(CONFIG | {"partition": wrong})

    def test_products_modulo_a_prime_match_python(self):
        # Primes with one, two and three coprime parts below them, operands that reach the prime and wider
        # ones, zeros, squares, constant factors and a chain of products.
        functions = {
            "above the prime": ([4, 4], 4, "def f(a, b): return a * b % 13"),
            "below the prime": ([4, 4], 5, "def f(a, b): return a * b % 17"),
            "wide operands": ([5, 5], 3, "def f(a, b): return a * b % 7"),
            "no power of four": ([4, 4], 5, "def f(a, b): return a * b % 23"),
            "three parts": ([5, 5], 5, "def f(a, b): return a * b % 31"),
            "cube with a constant": ([5], 5, "def f(a): return 3 * a * a * a % 29"),
            "square and another": ([4, 4], 4, "def f(a, b): return a * a * b % 11"),
            "never zero": ([3, 3], 5, "def f(a, b): return (a + 1) * (b + 2) % 19"),
            "two steps": ([3, 3, 3], 4, "def f(a, b, c): return a * b % 11 * c % 11"),
            "constant that vanishes": ([3, 3], 4, "def f(a, b): return 11 * a * b % 11"),
        }
        some = KEEP_ALL | {key: [value] for key, value in BASE.items()} | {"modular": ["logarithm"]} | {
            key: list(CHOICES[key]) for key in ("exponent", "inverse", "operand", "plane", "outer")} | {
            "adder": ["ripple", "timed0"]}
        for name, (fields, outputs, source) in functions.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                case = self.write(directory, fields, outputs, source)
                self.assertTrue(fa.compile_case(case, rows(fields, outputs, source), some, Path(directory) / "out"))

    def test_logarithms_need_a_product_and_a_prime(self):
        shapes = {}
        for modulus in (13, 15):
            for source in (f"def f(a, b): return a * b % {modulus}", f"def f(a, b): return (a * b + 1) % {modulus}"):
                style = fa.Style(BASE | {"modular": "logarithm"})
                fa.build(source, dict(inputs=8, outputs=4, fields=[4, 4]), style)
                shapes[source] = "modular" in style.used
        self.assertEqual(list(shapes.values()), [True, False, False, False])

    def test_logarithms_are_shallow(self):
        source = "def f(a, b): return a * b % 61"
        product = min(self.graph(source, [6, 6], 6, adder="timed0", multiplier="timed", divisor=d).depth
                      for d in fa.STYLES["divisor"])
        self.assertLess(self.graph(source, [6, 6], 6, modular="logarithm").depth * 3, product * 2)

    def test_remainder_in_carry_save_form_matches_python(self):
        some = KEEP_ALL | {key: [value] for key, value in BASE.items()} | {
            key: list(CHOICES[key]) for key in ("carry_save", "comparator")} | {"adder": ["ripple", "timed0"]}
        for divisor in (3, 5, 7, 12, 37, 100, 113):
            for source in (f"def f(a, b): return a * b % {divisor}", f"def f(a, b): return (a << 5 | b) % {divisor}",
                           f"def f(a, b):\n p = a * b\n return p % {divisor} ^ p >> 8"):
                with self.subTest(source), tempfile.TemporaryDirectory() as directory:
                    case = self.write(directory, [5, 5], 7, source)
                    self.assertTrue(fa.compile_case(case, rows([5, 5], 7, source), some, Path(directory) / "out"))

    def test_square_is_folded(self):
        square = self.ands("def f(a): return a * a", [8], 16)
        self.assertLess(square * 3, self.ands("def f(a, b): return a * b", [8, 8], 16) * 2)

    def graph(self, source, fields, outputs, **style):
        return fa.build(source, dict(inputs=sum(fields), outputs=outputs, fields=fields), BASE | style)

    def test_timed_adder_is_shallow_and_trades_depth_for_gates(self):
        for source, fields, outputs in (("def f(a, b): return a * b", [7, 7], 14),
                                        ("def f(a, b): return a + b", [8, 8], 9)):
            graphs = {adder: self.graph(source, fields, outputs, adder=adder, multiplier="dadda")
                      for adder in fa.STYLES["adder"]}
            fast, slow = graphs["timed0"], graphs["timed6"]
            self.assertEqual(fast.depth, min(graph.depth for graph in graphs.values()))
            self.assertLess(slow.ands, fast.ands)
            self.assertLessEqual(slow.depth, fast.depth + 6)

    def test_parallel_digit_selection(self):
        source = "def f(a, b): return a % b if b else a"
        graph = self.graph(source, [8, 4], 8, quotient_bits=4, adder="timed0")
        self.assertLessEqual(graph.depth, 30)
        self.assertLess(graph.ands, 850)

    def test_more_digits_at_once_are_shallower(self):
        root = "from math import isqrt\ndef f(a): return isqrt(a)"
        depths = [self.graph(root, [12], 6, root_bits=n, adder="timed0").depth for n in (1, 2, 8)]
        self.assertEqual(depths, sorted(depths, reverse=True))
        divide = "def f(a, b): return a // b if b else 255"
        depths = [self.graph(divide, [8, 4], 8, quotient_bits=n, adder="timed0").depth for n in (1, 2)]
        self.assertLess(depths[1], depths[0])

    def test_prefix_parity_is_regrouped(self):
        source = ("def f(x):\n y = p = 0\n for i in range(12):\n  p ^= x >> i & 1\n  y |= p << i\n return y")
        written, blocks = (self.graph(source, [12], 12, chain=c) for c in ("written", "blocks4"))
        self.assertEqual((written.ands, written.depth), (33, 22))
        self.assertLess(blocks.depth, 12)
        self.assertLess(blocks.ands, 3 * written.ands)

    def test_timed_parity_waits_for_late_terms(self):
        parity = "def f(x):\n y = p = 0\n for i in range(12):\n  p ^= x >> i & 1\n  y |= p << i\n return y"
        self.assertEqual(self.graph(parity, [12], 12, chain="timed").depth, 8)  # 4 levels of XOR
        late = "def f(a, b, c, d, e, g): return (a == 255) ^ b ^ c ^ d ^ e ^ g"
        widths = [8, 1, 1, 1, 1, 1]
        depths = {c: self.graph(late, widths, 1, chain=c).depth for c in fa.STYLES["chain"]}
        self.assertEqual(depths["timed"], min(depths.values()))
        self.assertLess(depths["timed"], depths["written"])

    def test_masked_difference_becomes_two_majorities(self):
        source = "def f(a, b, c, d):\n flip = (a ^ b) & (a ^ c ^ d)\n return (a ^ flip) | (b ^ flip) << 1"
        # c ^ d takes 3 gates, the first majority 4, and the second shares two of them.
        self.assertEqual(self.ands(source, [1, 1, 1, 1], 2), 9)

    def test_consecutive_swaps_become_one(self):
        source = "def f(a, s, t): return a >> (s ^ t) & 1 | (a >> (s ^ t ^ 1) & 1) << 1"
        swaps = ("def f(a, s, t):\n b = a >> s & 1 | (a >> (s ^ 1) & 1) << 1\n"
                 " return b >> t & 1 | (b >> (t ^ 1) & 1) << 1")
        self.assertEqual(self.ands(swaps, [2, 1, 1], 2), self.ands(source, [2, 1, 1], 2))

    def test_choices_that_do_not_matter_are_built_once(self):
        every = KEEP_ALL | {name: list(choices) for name, choices in CHOICES.items()}
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(fa, "build", wraps=fa.build) as build:
            source = "def f(a, b): return a + b"
            fa.compile_case(self.write(directory, [3, 3], 4, source), rows([3, 3], 4, source), every,
                            Path(directory) / "out")
            self.assertEqual(build.call_count, len(fa.STYLES["adder"]))

    def test_unknown_choice_is_refused_even_when_unused(self):
        with self.assertRaisesRegex(ValueError, "chain"):
            fa.styles(CONFIG | {"chain": ["written", "blocks8"]})
        for digits in ("2-", "0", 9, "1-x"):
            with self.subTest(digits), self.assertRaisesRegex(ValueError, "root_bits"):
                fa.styles(CONFIG | {"root_bits": [digits]})
        with self.assertRaisesRegex(ValueError, "margin"):
            fa.styles({k: v for k, v in CONFIG.items() if k != "margin"})
        for margin in ("0.1", None, True, -1):
            with self.subTest(margin), self.assertRaisesRegex(ValueError, "margin"):
                fa.styles(CONFIG | {"margin": margin})
        for choices in ([], ["written", "timed", "written"]):
            with self.subTest(choices), self.assertRaisesRegex(ValueError, "chain"):
                fa.styles(CONFIG | {"chain": choices})

    def test_digit_plans(self):
        for choice, count, plan in ((1, 3, [1, 1, 1]), (3, 8, [2, 3, 3]), ("1-2", 6, [1, 2, 2, 1]),
                                    ("3-2-3", 8, [3, 2, 3]), ("3-5", 6, [3, 3]), ("3", 8, [3, 3, 2]), (8, 5, [5])):
            self.assertEqual(fa._plan(choice, count), plan)

    def test_fewest_signed_digits(self):
        for value in range(1, 64):
            digits = fa._signed_digits(value)
            self.assertEqual(sum(sign << k for k, sign in digits), value)
            self.assertTrue(all(b[0] - a[0] > 1 for a, b in zip(digits, digits[1:])))

    def test_graphs_far_from_the_front_are_dropped(self):
        records = [dict(depth=d, ands=a) for d, a in ((5, 100), (6, 109), (6, 111), (7, 50), (8, 56), (9, 55))]
        self.assertEqual([(r["depth"], r["ands"]) for r in fa.near(records, 0.1)],
                         [(5, 100), (6, 109), (7, 50), (9, 55)])

    def test_timed_sum_is_shallower_and_trades_depth_for_gates(self):
        for source, fields in (("def f(a, b): return a * b", [7, 7]), ("def f(a): return a * a", [12])):
            outputs = 14 if len(fields) == 2 else 24
            dadda = self.graph(source, fields, outputs, adder="timed0", multiplier="dadda")
            for kind in fa.HEIGHTS:
                fast, slow = (self.graph(source, fields, outputs, adder=a, multiplier=kind) for a in ("timed0", "timed4"))
                self.assertLess(fast.depth, dadda.depth)
                self.assertLess(slow.ands, fast.ands)
                self.assertLessEqual(slow.depth, fast.depth + 4)

    def test_adding_the_constant_one_is_as_fast_with_the_cheap_adder(self):
        for fast in (False, True):
            circuit = fa.Circuit(2, {})
            total, carry = circuit._cell(1, 2, 4, fast)  # literals of the two inputs
            self.assertEqual((circuit.b.level(total), circuit.b.level(carry)), (2, 1))

    def test_multiples_of_a_late_root_come_from_one_sum(self):
        root = "from math import isqrt\ndef f(a): return isqrt(a)"
        shared, direct = (self.graph(root, [14], 7, root_bits="1-3", adder="timed0", multiples=m)
                          for m in ("shared", "direct"))
        self.assertLess(direct.depth, shared.depth)

    def test_first_starts_are_spread_over_the_front(self):
        self.assertEqual(fa.spread(list(range(9))), [0, 8, 4, 2, 6, 1, 3, 5, 7])
        self.assertEqual([fa.spread(list(range(n))) for n in range(3)], [[], [0], [0, 1]])

    def test_radix4_rows_save_gates(self):
        for fields in ([8, 8], [10, 6]):
            source, outputs = "def f(a, b): return a * b", sum(fields)
            self.assertLess(self.ands(source, fields, outputs, multiplier="radix4"),
                            self.ands(source, fields, outputs, multiplier="greedy"))

    def test_guard_that_the_divider_already_meets_is_free(self):
        self.assertEqual(self.ands("def f(a, b): return a // b if b else 63", [6, 6], 6),
                         self.ands("def f(a, b): return a // b", [6, 6], 6))

    def test_two_shifts_become_one_rotation(self):
        for amount in ("k", "(-k % 8)"):
            source = f"def f(a, k): return (a << {amount} | a >> 8 - {amount}) & 255"
            self.assertLess(self.ands(source, [8, 3], 8), 80)  # three stages of eight multiplexers are 72

    def test_wide_shift_amount_keeps_the_plain_shifter(self):
        # A row for each of the 4096 values of k would take a minute to build.
        with mock.patch.object(fa.Circuit, "lookup", side_effect=AssertionError("built rows")):
            self.ands("def f(a, k): return (a << (k + 1)) & 255", [4, 12], 8)
            with self.assertRaisesRegex(AssertionError, "built rows"):
                self.ands("def f(a, k): return (a << (k + 1)) & 255", [4, 3], 8)

    def test_too_many_inputs_are_refused_before_building(self):
        with self.assertRaisesRegex(ValueError, "limit"):
            fa.build("def f(a): return a", dict(inputs=fa.MAX_INPUTS + 1, outputs=1), BASE)

    def test_masked_xor_becomes_a_swap(self):
        source = "def f(a, b, k):\n d = (a ^ b) & k\n return (a ^ d) | (b ^ d) << 1"
        self.assertEqual(self.ands(source, [1, 1, 1], 2), 6)

    def test_twenty_inputs(self):
        graph = fa.build("def f(a, b): return a + b", dict(inputs=20, outputs=11, fields=[10, 10]), BASE)
        self.assertEqual(len(graph.inputs), 20)

    def test_fields_must_cover_the_inputs(self):
        for fields in ([2, 2], [2, 4]):
            with self.subTest(fields), self.assertRaisesRegex(ValueError, "fields"):
                fa.build("def f(a, b): return a", dict(inputs=5, outputs=2, fields=fields), BASE)

    def test_wrong_truth_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            case = self.write(directory, [3], 3, "def f(a): return a ^ 1")
            with self.assertRaisesRegex(ValueError, "differs"):
                fa.compile_case(case, rows([3], 3, "def f(a): return a"), CONFIG, Path(directory) / "out")

    def test_constant_divisors(self):
        for divisor in (3, 10, 37, 113, 255, 300, 511):
            source = f"def f(a): return a // {divisor} << 9 | a % {divisor}"
            for style in (dict(divisor="reciprocal"), dict(divisor="reciprocal", residue="folded")):
                with self.subTest(divisor, **style):
                    graph = self.graph(source, [9], 18, adder="timed0", multiplier="timed", **style)
                    self.assertLess(graph.depth, 32)

    def test_unsupported_code_is_refused(self):
        for source in (
            "def f(a):\n while a:\n  a >>= 1\n return a",
            "def f(a): return sum(range(a))",
            "def f(a):\n if a:\n  return 1",
            "def f(a):\n for i in range(3):\n  if a >> i & 1:\n   return i\n return 3",
            "def f(a):\n v = [1]\n if a:\n  v = [2]\n  v[0] = 3\n return v[0]",
            "def f(a):\n v = [1]\n if a:\n  v[1:] = [3]\n return v[0]",
            "def f(a):\n v, w = [1], [2]\n if a:\n  (v if a & 1 else w)[0] = 3\n return v[0]",
            "def f(a): return 0 < abs(a) < 3",
            "def f(a): return (a - 3) // 3",
            "def f(a): return 1 << (a - 3)",
            "def f(a): return [1, 2][a]",
            "def f(a): return a / 2.0",
            "def f(a):\n _old1 = 1\n if a:\n  _old1 = 2\n return _old1",
        ):
            with self.subTest(source), self.assertRaises((fa.Unsupported, TypeError)):
                fa.build(source, dict(inputs=3, outputs=3), BASE)


if __name__ == "__main__":
    unittest.main()

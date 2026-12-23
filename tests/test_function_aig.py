"""Compiled functions match Python on every input, for every template choice."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from harness import function_aig as fa

ROOT = Path(__file__).resolve().parents[1]
CONFIG = json.loads((ROOT / "configs/baseline/function.json").read_text())
BASE = {name: choices[0] for name, choices in fa.STYLES.items()}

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
    "constant": ([2], 3, "def f(a): return 5"),
}
CASES = ("ex259", "ex264", "ex269", "ex274", "ex279", "ex284", "ex289", "ex294", "ex299")


def rows(fields, outputs, source):
    env = {}
    exec(source, env)
    values = []
    for x in range(1 << sum(fields)):
        args = []
        for width in fields:
            args.append(x & (1 << width) - 1)
            x >>= width
        values.append(env["f"](*args))
    return "".join("".join(str(v >> bit & 1) for v in reversed(values)) + "\n" for bit in range(outputs)).encode()


class FunctionAigTest(unittest.TestCase):
    def write(self, directory, fields, outputs, source):
        case = Path(directory) / "case"
        case.mkdir()
        (case / "function.py").write_text(source)
        (case / "case.json").write_text(json.dumps(
            dict(inputs=sum(fields), outputs=outputs, depth=64, fields=fields)))
        return case

    def test_every_template_matches_python(self):
        every = {name: list(choices) for name, choices in fa.STYLES.items()}
        for name, (fields, outputs, source) in FUNCTIONS.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                case = self.write(directory, fields, outputs, source)
                records = fa.compile_case(case, rows(fields, outputs, source), every, Path(directory) / "out")
                self.assertTrue(records[0]["pareto"])

    def test_calibration_cases_compile_and_repeat(self):
        for name in CASES:
            case = ROOT / "data/baseline" / name
            shape = json.loads((case / "case.json").read_text())
            source = (case / "function.py").read_text()
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                truth = rows([shape["inputs"]], shape["outputs"], source)
                one = {key: [value] for key, value in BASE.items()}
                first = fa.compile_case(case, truth, one, Path(directory) / "a")
                self.assertEqual(first, fa.compile_case(case, truth, one, Path(directory) / "b"))

    def ands(self, source, fields, outputs, **style):
        return fa.build(source, dict(inputs=sum(fields), outputs=outputs, fields=fields), BASE | style).ands

    def test_square_is_folded(self):
        square = self.ands("def f(a): return a * a", [8], 16)
        self.assertLess(square * 3, self.ands("def f(a, b): return a * b", [8, 8], 16) * 2)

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

    def test_unsupported_code_is_refused(self):
        for source in (
            "def f(a):\n while a:\n  a >>= 1\n return a",
            "def f(a): return sum(range(a))",
            "def f(a):\n if a:\n  return 1\n return 0",
            "def f(a): return (a - 3) // 3",
            "def f(a): return 1 << (a - 3)",
            "def f(a): return 0 < a < 3",
            "def f(a): return [1, 2][a]",
            "def f(a): return a / 2.0",
            "def f(a):\n _old1 = 1\n if a:\n  _old1 = 2\n return _old1",
        ):
            with self.subTest(source), self.assertRaises((fa.Unsupported, TypeError)):
                fa.build(source, dict(inputs=3, outputs=3), BASE)


if __name__ == "__main__":
    unittest.main()

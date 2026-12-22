import unittest

from bench.run import dimensions
from bench.verify import verify


class VerifyTests(unittest.TestCase):
    def test_shared_cone_and_unused_gate(self):
        ascii_graph = (b"aag 7 2 0 3 3\n4\n2\n8\n9\n6\n"
                       b"8 6 4\n6 4 3\n14 2 4\ni0 x\no1 inv\nc\nnotes\n")
        binary = b"aig 5 2 0 3 3\n8\n9\n6\n" + bytes([1, 3, 2, 4, 6, 2])
        for graph in (ascii_graph, binary):
            self.assertEqual(verify(graph, b"0010\n1101\n0010\n"),
                             dict(equivalent=True, ands=2, depth=2, counterexample=None))

    def test_constants(self):
        self.assertEqual(verify(b"aig 0 0 0 2 0\n0\n1\n", b"0\r\n1"),
                         dict(equivalent=True, ands=0, depth=0, counterexample=None))

    def test_first_failure_in_any_output(self):
        result = verify(b"aag 2 2 0 2 0\n2\n4\n2\n4\n", b"0010\n1110")
        self.assertFalse(result["equivalent"])
        self.assertEqual(result["counterexample"], 1)

    def test_full_width(self):
        data = b"aig 17 16 0 1 1\n34\n" + bytes([2, 30])
        truth = bytes(48 + ((x >> 15) & x & 1) for x in reversed(range(65536)))
        self.assertTrue(verify(data, truth)["equivalent"])
        wrong = bytes([truth[0] ^ 1]) + truth[1:]
        self.assertEqual(verify(data, wrong)["counterexample"], 65535)

    def test_twenty_inputs(self):
        n = 20
        data = b"aig 21 20 0 1 1\n42\n" + bytes([2, 38])
        truth = bytes(48 + ((x >> 19) & x & 1) for x in reversed(range(1 << n)))
        self.assertEqual(verify(data, truth), dict(equivalent=True, ands=1, depth=1, counterexample=None))
        for x in (0, 65536, (1 << n) - 1):
            wrong = bytearray(truth)
            wrong[-1 - x] ^= 1
            with self.subTest(x=x):
                self.assertEqual(verify(data, bytes(wrong))["counterexample"], x)
        with self.assertRaisesRegex(ValueError, "I <= 20"):
            verify(b"aig 21 21 0 1 0\n0\n", b"0")

    def test_case_must_fit_the_truth_limit(self):
        self.assertEqual(dimensions(dict(inputs=20, outputs=64, depth=0)), (20, 64))
        self.assertEqual(dimensions(dict(inputs=16, outputs=256, depth=0)), (16, 256))
        with self.assertRaisesRegex(ValueError, "65 MiB truth limit"):
            dimensions(dict(inputs=20, outputs=65, depth=0))
        with self.assertRaisesRegex(ValueError, "inputs"):
            dimensions(dict(inputs=21, outputs=1, depth=0))

    def test_multibyte_delta(self):
        data = b"aig 65 1 0 1 64\n130\n" + bytes([2, 0])*63 + bytes([128, 1, 0])
        self.assertEqual(verify(data, b"10")["ands"], 1)

    def test_ascii_error_positions(self):
        header = b"aag 2 1 0 1 1\n"
        body = header + b"2\n4\n"
        for data, message in (
            (b"debug\n", "line 1.*aag M I 0 O A"),
            (b"aag 2 1 0 x 1\n", "line 1, field 5.*decimal"),
            (header + b"3\n", "literal 3 on line 2.*even"),
            (header + b"2\n4", "line 3.*newline"),
            (body, "Missing AIGER line 4"),
            (b"aig 1 1 0 1 0\n4\n", "Undefined output literal 4 on line 2"),
            (body + b"4 2 6\n", "Undefined AND operand 6 on line 4"),
            (body + b"4 4 2\n", "Cycle through AND literal 4 on line 4"),
            (body + b"4 2\n", "line 4.*lhs rhs rhs.*3 unsigned"),
            (body + b"4 -1 2\n", "line 4.*field 2.*decimal"),
            (body + b"2 0 2\n", "repeated literal 2 on line 4"),
        ):
            with self.subTest(data=data), self.assertRaisesRegex(ValueError, message):
                verify(data, b"10")

    def test_symbol_diagnostics_keep_strict_validation(self):
        graph = b"aag 1 1 0 1 0\r\n2\r\n2\r\ni0 input\r\n"
        for tail, message in (
            (b"\n", "blank line at line 5.*Remove"),
            (b"\r\n", "blank line at line 5.*Remove"),
            (b"\no0 name\n", "blank line at line 5"),
            (b"debug\n", "trailing data at line 5.*stderr"),
            (b"i0 again\n", "symbol index 0 at line 5.*once"),
            (b"o1 out\n", "symbol index 1 at line 5.*zero-based"),
            (b"ox out\n", "symbol index at line 5.*decimal"),
        ):
            with self.subTest(tail=tail), self.assertRaisesRegex(ValueError, message):
                verify(graph + tail, b"10")
        self.assertTrue(verify(graph + b"o0 out\nc\nnotes\n", b"10")["equivalent"])

    def test_binary_error_offsets(self):
        prefix = b"aig 1 0 0 1 1\n2\n"
        for body, offset in ((b"\x80", 1), (b"\x80" * 3, 2), (b"\0\0", 0), (b"\2\0\n", 2)):
            with self.subTest(body=body), self.assertRaisesRegex(ValueError, f"byte offset {len(prefix) + offset}"):
                verify(prefix + body, b"0")

    def test_malformed(self):
        for data in (b"", b"aig 0 0 0 0 0\n", b"aig 1 0 1 1 0\n0\n0\n",
                     b"aig 1 0 0 1 1\n2\n\x80", b"aig 0 0 0 1 0\n2\n",
                     b"aig 1 0 0 1 1\n2\n\x00\x00", b"aag 1 0 0 1 1\n0\n2 2 0\n",
                     b"aag 2 0 0 1 2\n2\n2 4 0\n4 2 0\n",
                     b"aag 2 0 0 1 2\n2\n2 0 0\n2 0 0\n",
                     b"aag 1 0 0 1 0\n0\ntrailing\n", b"aig 17 17 0 1 0\n0\n"):
            with self.subTest(data=data), self.assertRaises(ValueError):
                verify(data, b"0")
        for truth in (b"", b"1", b"1x", b"01\n00", b" 0"):
            with self.subTest(truth=truth), self.assertRaises(ValueError):
                verify(b"aig 1 1 0 1 0\n2\n", truth)


if __name__ == "__main__":
    unittest.main()

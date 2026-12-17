import unittest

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

    def test_multibyte_delta(self):
        data = b"aig 65 1 0 1 64\n130\n" + bytes([2, 0])*63 + bytes([128, 1, 0])
        self.assertEqual(verify(data, b"10")["ands"], 1)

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

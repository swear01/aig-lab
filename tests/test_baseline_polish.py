import unittest

from bench.verify import verify
from harness.baseline_polish import polish, substitute


class PolishTest(unittest.TestCase):
    def test_observability_and_inverted_output(self):
        # ~(a & b & a): the inner AND may become b because a masks its errors.
        graph = b"aag 4 2 0 1 2\n2\n4\n9\n6 2 4\n8 6 2\n"
        case = dict(inputs=2, outputs=1, depth=2)
        result, trace = polish(graph, b"0111\n", case, 2)
        self.assertEqual([(p["ands"], p["depth"]) for p in trace], [(2, 2), (1, 1)])
        self.assertTrue(verify(result, b"0111\n")["equivalent"])
        self.assertIsNone(substitute(result))
        for truth, depth, limit in [(b"1111\n", 2, 2), (b"0111\n", 1, 2), (b"0111\n", 2, 1)]:
            with self.assertRaises(ValueError):
                polish(graph, truth, dict(case, depth=depth), limit)

    def test_multiple_outputs_and_reconvergence(self):
        graph = b"aag 5 2 0 2 3\n2\n4\n6\n10\n6 2 4\n8 6 7\n10 8 6\n"
        _, trace = polish(graph, b"1000\n0000\n", dict(inputs=2, outputs=2, depth=3), 3)
        self.assertEqual(trace[-1]["ands"], 1)

    def test_binary_and_sparse_ids(self):
        for graph in (b"aig 2 1 0 1 1\n4\n\x02\x00", b"aag 7 1 0 1 1\n6\n14\n14 6 6\n"):
            _, trace = polish(graph, b"10\n", dict(inputs=1, outputs=1, depth=1), 1)
            self.assertEqual(trace[-1]["ands"], 0)

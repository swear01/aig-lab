"""aigblocks: built graphs compute their tables; external tools are faked."""

import contextlib
import io
import json
from pathlib import Path
import random
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "harness/images"))

import aigblocks as ab
from aigblocks import __main__ as cli, construct, tradeoff, transforms

N = 6
RNG = random.Random(7)
ROWS = [RNG.getrandbits(1 << N) for _ in range(3)]


def same(graph, rows=ROWS, n=N):
    return construct.tables_of(graph) == (n, list(rows))


def chain(n=6):
    """AND of all inputs as a chain: depth n-1."""
    b = ab.Gates(n)
    out = b.words[0][0]
    for x in b.words[0][1:]:
        out = b.and_(out, x)
    b.output([out])
    return b.aig()


def tree(n=6):
    b = ab.Gates(n)
    b.output([b.all_(b.words[0])])
    return b.aig()


class Temporary(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)


class ConstructTest(unittest.TestCase):
    def test_builders_compute_the_tables(self):
        for name, graph in (("bdd", ab.from_bdd(N, ROWS)), ("order", ab.from_bdd(N, ROWS, [2, 0, 1, 5, 4, 3])),
                            ("davio", ab.from_davio(N, ROWS)), ("sop", ab.from_sop(N, ROWS)),
                            ("shannon", ab.from_shannon(N, ROWS, 4, ab.from_sop))):
            with self.subTest(name):
                self.assertTrue(same(graph))

    def test_constants_and_single_literals(self):
        full = (1 << (1 << N)) - 1
        rows = [0, full, construct._mask(N, 2), construct._mask(N, 2) ^ full]
        for build in (ab.from_bdd, ab.from_davio, ab.from_sop):
            graph = build(N, rows)
            self.assertEqual((graph.ands, construct.tables_of(graph)[1]), (0, rows))

    def test_cubes_cover_the_table(self):
        for row in ROWS:
            cover = ab.cubes(N, row)
            table = sum(1 << x for x in range(1 << N)
                        if any(all(x >> v & 1 == value for v, value in cube) for cube in cover))
            self.assertEqual(table, row)

    def test_order_must_be_a_permutation(self):
        with self.assertRaises(ValueError):
            ab.from_bdd(N, ROWS, [0, 1, 2])

    def test_symmetric_groups(self):
        b = ab.Gates(5)
        x = b.words[0]
        b.output([b.parity(x[:4]), b.and_(b.all_(x[:4]), x[4])])
        graph = b.aig()
        n, rows = construct.tables_of(graph)
        self.assertEqual(ab.symmetric_groups(n, rows), [[0, 1, 2, 3]])
        self.assertTrue(same(ab.from_symmetric(n, rows), rows, n))

    def test_symmetric_group_must_be_symmetric(self):
        builder = ab.Gates(3)
        x = builder.words[0]
        builder.output([builder.and_(x[0], builder.or_(x[1], x[2]))])
        n, rows = ab.tables_of(builder.aig())
        for group in ([0, 1], [1, 1], [1, 3], []):
            with self.assertRaises(ValueError):
                ab.from_symmetric(n, rows, group)

    def test_order_search_keeps_the_function(self):
        order, graph = ab.order_search(lambda o: ab.from_bdd(N, ROWS, o), N, 0.2)
        self.assertEqual(sorted(order), list(range(N)))
        self.assertTrue(same(graph))
        self.assertLessEqual(graph.ands, ab.from_bdd(N, ROWS).ands)


class MeasureLocalTest(unittest.TestCase):
    def setUp(self):
        self.graph = ab.from_bdd(N, ROWS)

    def test_stats_check_and_critical(self):
        info = ab.stats(tree())
        self.assertEqual((info["ands"], info["depth"], info["output_supports"]), (5, 3, [list(range(6))]))
        self.assertTrue(ab.check(chain(), tree())["equivalent"])
        other = ab.from_bdd(N, [ROWS[0] ^ 1 << 9, *ROWS[1:]])
        self.assertEqual(ab.check(other, self.graph)["counterexample"], 9)
        found = ab.critical(chain(), 3)
        self.assertEqual(found["limit"], 3)
        self.assertEqual(min(found["slack"].values()), -2)
        self.assertEqual(len(ab.critical(chain())["critical"]), 5)

    def test_cone_replace_merge(self):
        self.assertEqual(construct.tables_of(ab.cone(self.graph, [2, 0]))[1], [ROWS[2], ROWS[0]])
        sop = ab.from_sop(N, ROWS)
        self.assertTrue(same(ab.replace_outputs(self.graph, [1], ab.cone(sop, [1]))))
        self.assertTrue(same(ab.merge([self.graph, sop])))
        self.assertTrue(same(ab.merge([self.graph, sop], lambda output, cones: output % 2)))
        with self.assertRaises(ValueError):
            ab.merge([self.graph, tree()])

    def test_window_stitches_back(self):
        for root in self.graph.order[::5]:
            part, stitch = ab.window(self.graph, root, 5)
            self.assertLessEqual(len(part.inputs), 5)
            self.assertTrue(same(stitch(ab.from_sop(*construct.tables_of(part)))))
        with self.assertRaises(ValueError):
            ab.window(self.graph, self.graph.inputs[0])

    def test_rewrite_windows_keeps_the_function(self):
        start = ab.from_davio(N, ROWS)
        graph = ab.rewrite_windows(start, lambda part: ab.from_sop(*construct.tables_of(part)), 5, 40)
        self.assertTrue(same(graph))
        self.assertLessEqual(graph.ands, start.ands)


class TransformTest(unittest.TestCase):
    def capture(self, function, *args):
        """Run a transform with a fake tool that copies its input; return the script."""
        seen = []

        def fake(argv, timeout=None, cwd=None):
            seen.append(argv[-1] if argv[0] != "aig" else (cwd / "flow.txt").read_text())
            (cwd / "out.aig").write_bytes((cwd / "in.aig").read_bytes())
            return ""

        with patch.object(transforms, "run", fake):
            function(tree(), *args)
        return seen[0]

    def test_abc_scripts(self):
        self.assertIn("strash; dc2; strash; write_aiger", self.capture(ab.abc, "dc2"))
        self.assertIn("&get; &dc2; &put;", self.capture(ab.abc, "&dc2"))
        self.assertIn("&deepsyn -T 3 -S 1; &put", self.capture(ab.deepsyn, 3, 102))
        with self.assertRaises(ValueError):
            ab.abc(tree(), "&dc2; balance")
        with self.assertRaises(ValueError):
            ab.recipe(tree(), "nothing")

    def test_gpu_bounds_optimizers_at_no_less_than_the_current_depth(self):
        self.assertIn("\nkick3 --max-depth 9\nstats\n", self.capture(ab.gpu, "kick3; stats", 9))
        self.assertIn("\nkick3 --max-depth 3\n", self.capture(ab.gpu, "kick3", 1))

    def test_apply_step_grammar(self):
        with patch.object(transforms, "abc", return_value="abc") as abc, \
                patch.object(transforms, "gpu", return_value="gpu") as gpu:
            self.assertEqual(ab.apply(tree(), "compress"), "abc")
            self.assertEqual(ab.apply(tree(), "abc:dc2"), "abc")
            self.assertEqual(ab.apply(tree(), "gpu:kick3", 8), "gpu")
            ab.apply(tree(), "deepsyn:9", timeout=2)
        self.assertEqual(gpu.call_args.args[1:], ("kick3", 8, None))
        self.assertEqual(abc.call_args.args[1], "&deepsyn -T 1 -S 0")
        self.assertEqual(ab.apply(tree(), lambda g: g.ands), 5)
        with self.assertRaises(ValueError):
            ab.apply(tree(), "bad:thing")

    def test_failed_tools_raise(self):
        with self.assertRaises(ab.ToolError):
            ab.core.run(["false"])
        with self.assertRaises(ab.ToolError):
            ab.core.run(["sleep", "5"], 0.1)
        with patch.object(transforms, "run", return_value="boom"), self.assertRaisesRegex(ab.ToolError, "boom"):
            ab.abc(tree(), "dc2")


class TradeoffTest(unittest.TestCase):
    def test_depth_fix(self):
        steps = {"same": chain(), "balance": tree()}
        with patch.object(tradeoff, "apply", lambda g, step, *a: steps[step]):
            self.assertEqual(ab.depth_fix(chain(), 3, ("same", "balance")).depth, 3)
            with self.assertRaises(ab.DepthError) as failed:
                ab.depth_fix(chain(), 2, ("same", "balance"))
        self.assertEqual(failed.exception.graph.depth, 3)

    def test_shrink_under_respects_the_limit(self):
        start = ab.from_davio(N, ROWS)
        small = ab.from_sop(*construct.tables_of(tree()))
        with patch.object(tradeoff, "apply", lambda g, step, *a: small):
            self.assertEqual(ab.shrink_under(start, start.depth).ands, small.ands)
            with self.assertRaises(ValueError):
                ab.shrink_under(chain(), 2)
        with patch.object(tradeoff, "apply", side_effect=ab.ToolError("gone")), self.assertRaises(ab.ToolError):
            ab.shrink_under(start, start.depth)

    def test_critical_depth_shortens_a_chain(self):
        graph = ab.critical_depth(chain(8), 4, size=8)
        self.assertLessEqual(graph.depth, 4)
        self.assertTrue(ab.check(graph, chain(8))["equivalent"])


class SearchPartsTest(Temporary):
    def test_pool(self):
        pool = ab.Pool(self.dir / "p")
        self.assertIsNone(pool.best())
        self.assertEqual([pool.add(chain(), "a"), pool.add(tree(), "b", 0, True)], [0, 1])
        self.assertEqual(ab.Pool(self.dir / "p").get(1).depth, 3)
        self.assertEqual(pool.best(3)["id"], 1)
        self.assertEqual((pool.best()["id"], pool.best(checked=True)["id"]), (1, 1))
        self.assertEqual([e["id"] for e in pool.pareto()], [1])
        rng = random.Random(1)
        for how in ("best", "random", "pareto", "latest"):
            self.assertIn(ab.select(pool, how, rng)["id"], (0, 1))
        with self.assertRaises(ValueError):
            ab.select(pool, "other", rng)

    def test_accept_weighted_budget_parallel(self):
        self.assertFalse(ab.accept("strict", tree(), tree()))
        self.assertTrue(ab.accept("equal", tree(), tree()))
        self.assertTrue(ab.accept("slack:0", tree(), tree()))
        self.assertFalse(ab.accept("strict", chain(), tree(), 3))
        self.assertTrue(ab.accept(lambda *a: True, chain(), tree()))
        with self.assertRaises(ValueError):
            ab.accept("maybe", tree(), tree())
        picks = [ab.weighted(["a", "b"], {"a": (50, 50), "b": (0, 50)}, random.Random(i)) for i in range(50)]
        self.assertGreater(picks.count("a"), 40)
        self.assertIsNone(ab.Budget().left())
        self.assertLessEqual(ab.Budget(10).slice(0.5).left(), 5)
        self.assertTrue(ab.Budget(0).expired())
        done = ab.parallel(lambda i: 1 // i, [1, 0], 2)
        self.assertEqual(done[0], (1, 1))
        self.assertIsInstance(done[1][1], ZeroDivisionError)

    def wait(self, job, state):
        for _ in range(200):
            if job.status()["state"] == state:
                return job.status()
            time.sleep(0.02)
        self.fail(f"job never became {state}: {job.status()}")

    def test_jobs(self):
        job = ab.start(["sh", "-c", "echo hi; exit 3"], self.dir / "j")
        self.assertEqual(self.wait(job, "done"), dict(state="done", code=3, log=["hi"]))
        job = ab.start(["sleep", "30"], self.dir / "j")
        with self.assertRaises(ValueError):
            ab.start(["true"], self.dir / "j")
        ab.Job(self.dir / "j").stop()
        self.wait(job, "stopped")

    def test_a_job_that_died_before_recording_its_start_is_not_running(self):
        (self.dir / "job.json").write_text(json.dumps([2 ** 30, None]))
        (self.dir / "log").write_text("")
        self.assertEqual(ab.Job(self.dir).status()["state"], "stopped")
        ab.Job(self.dir).stop()


class CliTest(Temporary):
    def run_cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main([str(a) for a in argv])
        return code, out.getvalue().splitlines()

    def test_blocks_from_the_shell(self):
        out = self.dir / "o.aig"
        self.assertEqual(self.run_cli("gates", out, "--inputs", 3, "--expr", "[b.mux(x[0], x[1], x[2])]")[0], 0)
        for argv in (["from-bdd", out, out, "--order", "2,1,0"], ["from-davio", out, out, "--search", 0.05],
                     ["from-sop", out, out], ["from-shannon", out, out, "--var", 0], ["stats", out],
                     ["check", out, "--ref", out], ["critical", out], ["cone", out, out, "--outputs", "0"],
                     ["merge", out, out, out], ["pool", "add", self.dir / "p", out],
                     ["pool", "best", self.dir / "p"], ["pool", "get", self.dir / "p", "0", out]):
            with self.subTest(argv=argv[0]):
                code, lines = self.run_cli(*argv)
                self.assertEqual(code, 0, lines)
                json.loads(lines[-1])
        self.assertEqual(self.run_cli("accept", out, out, "--rule", "strict")[0], 1)
        code, lines = self.run_cli("stats", self.dir / "missing.aig")
        self.assertEqual(code, 2)
        self.assertIn("error", json.loads(lines[-1]))
        code, lines = self.run_cli("list")
        self.assertEqual(code, 0)
        self.assertIn("compress", "\n".join(lines))


if __name__ == "__main__":
    unittest.main()

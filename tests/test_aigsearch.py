"""The aigsearch example keeps the smallest equivalent graph within the depth limit (steps are faked)."""

import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "harness/images"))

import aigblocks as ab
import aigsearch


def graph(kind):
    """AND of six inputs: as a chain, a tree, a padded tree, or a smaller but wrong graph."""
    b = ab.Gates(6)
    x = b.words[0]
    if kind == "wrong":
        out = x[0]
    elif kind == "chain":
        out = x[0]
        for literal in x[1:]:
            out = b.and_(out, literal)
    else:
        out = b.all_(x)
        if kind == "padded":
            out = b.and_(out, b.and_(x[0], x[3]))
    b.output([out])
    return b.aig()


def fake_apply(source, step, max_depth=None, timeout=None, seed=0):
    if step == "gpu:kick3":
        raise ab.ToolError("aig exited 1: CUDA init failed\nno device")
    if step == "abc:fails":
        raise ab.ToolError("abc exited 1")
    return graph({"abc:good": "tree", "abc:wrong": "wrong"}.get(step, "tree"))


class SearchTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)
        patcher = patch.object(aigsearch, "apply", fake_apply)
        patcher.start()
        self.addCleanup(patcher.stop)

    def search(self, start, limit=8, **options):
        graph(start).write(self.dir / "in.aig")
        options.setdefault("steps", ["abc:good", "abc:wrong"])
        return aigsearch.Search(self.dir / "in.aig", self.dir / "out.aig", limit, 1.3, ab.Pool(self.dir / "pool"),
                                jobs=2, **options)

    def run_search(self, search):
        with contextlib.redirect_stderr(io.StringIO()):
            return search.run()

    def output(self):
        return ab.load(self.dir / "out.aig")

    def test_improves_and_rejects_inequivalent(self):
        summary = self.run_search(self.search("padded"))
        self.assertEqual((summary["ands"], summary["within_limit"]), (5, True))
        self.assertEqual(summary["improvements"], {"abc:good": 1})
        self.assertTrue(ab.check(self.output(), graph("tree"))["equivalent"])

    def test_check_at_the_end_falls_back_to_a_verified_graph(self):
        summary = self.run_search(self.search("padded", checking="end"))
        self.assertTrue(ab.check(self.output(), graph("tree"))["equivalent"])
        self.assertEqual(summary["ands"], self.output().ands)

    def test_check_never_is_the_callers_choice(self):
        summary = self.run_search(self.search("padded", checking="never"))
        self.assertEqual(summary["ands"], 0)

    def test_depth_limit(self):
        self.assertTrue(self.run_search(self.search("chain", 3))["within_limit"])
        summary = self.run_search(self.search("chain", 1))
        self.assertEqual((summary["within_limit"], summary["depth"]), (False, 3))

    def test_snapshots_and_resume(self):
        first = self.search("padded", keep="accepted", return_to="random", return_probability=0.5,
                            pick="weighted", rule="equal")
        self.run_search(first)
        entries = first.pool.entries()
        self.assertEqual(entries[0]["source"], "input")
        best = first.pool.best(8, checked=True)["id"]
        summary = self.run_search(self.search("padded", resume=best, steps=["abc:fails", "abc:good"]))
        self.assertEqual(summary["ands"], 5)
        wrong = first.pool.add(graph("wrong"))
        with self.assertRaises(ValueError):
            self.search("padded", resume=wrong)

    def test_failed_gpu_step_turns_the_gpu_off(self):
        summary = self.run_search(self.search("padded", steps=["gpu:kick3", "abc:good"]))
        self.assertTrue(summary["aig_failed"])
        self.assertEqual(summary["aig_error"], "no device")
        self.assertGreaterEqual(summary["aig_failures"], 1)

    def test_no_completed_step_is_not_success(self):
        with self.assertRaisesRegex(RuntimeError, "abc exited 1"):
            self.run_search(self.search("padded", steps=["abc:fails"]))

    def test_mistyped_step_is_rejected_at_once(self):
        for step in ("nope", "deepsyn:x", "abd:dc2", "abc:"):
            with self.assertRaisesRegex(ValueError, "unknown step"):
                self.search("padded", steps=[step])

    def test_gpu_only_steps_stop_when_the_gpu_fails(self):
        search = self.search("padded", steps=["gpu:kick3"])
        with self.assertRaisesRegex(RuntimeError, "no device"):
            self.run_search(search)

    def test_default_steps_follow_the_depth_limit(self):
        search = self.search("chain", 3, steps=None, aig=True)
        rng = aigsearch.random.Random(1)
        self.assertTrue(all(search.choose(rng, graph("chain")) in ab.DEPTH for _ in range(100)))
        chosen = {search.choose(rng, graph("tree")) for _ in range(500)}
        self.assertTrue({"compress", "deepsyn:5", "gpu:kick3", "dsd"} <= chosen)

    def test_command_line_and_config(self):
        graph("padded").write(self.dir / "in.aig")
        (self.dir / "c.json").write_text(json.dumps({"time": 1.2, "max-depth": 8, "step": ["abc:good"], "jobs": 1}))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = aigsearch.main([str(self.dir / "in.aig"), str(self.dir / "out.aig"),
                                   "--config", str(self.dir / "c.json")])
            missing = aigsearch.main([str(self.dir / "none.aig"), str(self.dir / "out.aig"),
                                      "--max-depth", "5", "--time", "1"])
        self.assertEqual((code, missing), (0, 2))
        self.assertEqual(json.loads(out.getvalue())["ands"], 5)

    def test_command_line_rejects_bad_numbers(self):
        for extra in (["--time", "0"], ["--time", "inf"], ["--time", "nan"], ["--time", "5", "--jobs", "0"],
                      ["--time", "5", "--max-depth", "0"], [], ["--time", "5", "--resume", "1"]):
            argv = ["in.aig", "out.aig", "--max-depth", "5", *extra]
            with self.subTest(extra=extra), patch("sys.stderr"), self.assertRaises(SystemExit) as stop:
                aigsearch.main(argv)
            self.assertEqual(stop.exception.code, 2)


if __name__ == "__main__":
    unittest.main()

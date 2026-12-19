"""aigsearch keeps the smallest equivalent graph within the depth limit (ABC is faked)."""

import importlib.util
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "aigsearch", Path(__file__).resolve().parents[1] / "harness/images/aigsearch.py")
aigsearch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(aigsearch)


def fake_abc(commands, timeout=None):
    """Graphs are 'ANDs LEVELS [bad]' text; compress2rs trims ANDs but adds a level, 'if -g' cuts levels."""
    read = re.match(r"read_aiger (\S+);", commands)
    if commands.startswith("cec "):
        first, second = commands.split()[1:]
        return "are equivalent" if "bad" not in Path(second).read_text() else "are NOT equivalent"
    ands, depth, *flags = Path(read[1]).read_text().split()
    ands, depth = int(ands), int(depth)
    if commands.endswith("print_stats"):
        return f"x: i/o = 2/1  and = {ands} lev = {depth}"
    flow, target = commands.split("; ", 1)[1].rsplit("; write_aiger ", 1)
    if "compress2rs" in flow:
        ands, depth = max(1, ands - 10), depth + 1
    if "if -g" in flow:
        depth = max(1, depth - 3)
    if "&deepsyn" in flow:
        flags = ["bad"]
    Path(target).write_text(" ".join([str(ands), str(depth), *flags]))
    return ""


class SearchTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)
        patcher = patch.object(aigsearch, "abc", fake_abc)
        patcher.start()
        self.addCleanup(patcher.stop)

    def search(self, ands, depth, limit, seconds=1.5):
        source = self.dir / "in.aig"
        source.write_text(f"{ands} {depth}")
        work = self.dir / "work"
        work.mkdir(exist_ok=True)
        return aigsearch.Search(source, self.dir / "out.aig", limit, seconds, 1, 2, False, work)

    def test_improves_within_depth_and_rejects_inequivalent(self):
        search = self.search(100, 5, 8)
        self.assertEqual(search.run(), 0)
        ands, depth = map(int, (self.dir / "out.aig").read_text().split()[:2])
        self.assertLess(ands, 100)
        self.assertLessEqual(depth, 8)
        self.assertNotIn("bad", (self.dir / "out.aig").read_text())

    def test_deep_input_is_pulled_under_the_limit(self):
        search = self.search(100, 20, 10)
        self.assertEqual(search.run(), 0)
        self.assertLessEqual(int((self.dir / "out.aig").read_text().split()[1]), 10)

    def test_unreachable_limit_exits_with_one(self):
        search = self.search(100, 20, 0)
        self.assertEqual(search.run(), 1)
        self.assertTrue((self.dir / "out.aig").exists())

    def test_score_prefers_depth_then_area(self):
        search = self.search(100, 5, 8)
        self.assertLess(search.score((200, 8)), search.score((50, 9)))
        self.assertLess(search.score((50, 9)), search.score((40, 10)))

    def test_unreadable_input_is_rejected(self):
        source = self.dir / "in.aig"
        source.write_text("")
        with patch.object(aigsearch, "measure", return_value=None):
            with self.assertRaises(ValueError):
                aigsearch.Search(source, self.dir / "o", 5, 1, 1, 1, False, self.dir)

    def test_worker_failure_is_not_success(self):
        search = self.search(100, 5, 8)
        with patch.object(aigsearch, "abc", side_effect=OSError("abc missing")), \
                patch.object(search, "apply", side_effect=OSError("aig missing")):
            with self.assertRaises(OSError):
                search.run()
        source = self.dir / "in.aig"
        with patch.object(aigsearch, "Search") as fake:
            fake.return_value.run.side_effect = OSError("gone")
            self.assertEqual(aigsearch.main([str(source), str(self.dir / "o"), "--max-depth", "5", "--time", "1"]), 2)

    def test_no_completed_flow_is_not_success(self):
        search = self.search(100, 5, 8)
        with patch.object(search, "apply", return_value=False):
            with self.assertRaises(RuntimeError):
                search.run()

    def test_measurement_timeout_rejects_candidate_and_bounds_input(self):
        def slow(commands, timeout=None):
            if commands.endswith("print_stats") and "trial" in commands:
                raise aigsearch.subprocess.TimeoutExpired("abc", timeout)
            return fake_abc(commands, timeout)
        seen = []
        def record(commands, timeout=None):
            seen.append(timeout)
            return slow(commands, timeout)
        with patch.object(aigsearch, "abc", record):
            search = self.search(100, 5, 8)
            self.assertIsNotNone(seen[0])
            self.assertEqual(search.run(), 0)
        self.assertEqual((self.dir / "out.aig").read_text(), "100 5")
        source = self.dir / "in.aig"
        with patch.object(aigsearch, "abc", side_effect=aigsearch.subprocess.TimeoutExpired("abc", 1)):
            with self.assertRaises(ValueError):
                aigsearch.Search(source, self.dir / "o", 5, 1, 1, 1, False, self.dir)

    def test_cec_timeout_follows_remaining_budget(self):
        seen = []
        def record(commands, timeout=None):
            if commands.startswith("cec "):
                seen.append(timeout)
            return fake_abc(commands, timeout)
        with patch.object(aigsearch, "abc", record):
            self.assertEqual(self.search(100, 5, 8, seconds=3).run(), 0)
        self.assertTrue(seen)
        self.assertFalse(hasattr(aigsearch, "CEC_SECONDS"))
        self.assertLessEqual(max(seen), 3.0)

    def test_aig_failure_is_counted_and_stops_aig_flows(self):
        failed = aigsearch.subprocess.CompletedProcess(["aig"], 1, b"", b"CUDA init failed\nno device\n")
        source = self.dir / "in.aig"
        source.write_text("100 5")
        work = self.dir / "work"
        work.mkdir()
        search = aigsearch.Search(source, self.dir / "out.aig", 8, 1.5, 1, 2, True, work)
        with patch.object(aigsearch.subprocess, "run", return_value=failed):
            self.assertFalse(search.apply("aig:kick3 --max-depth 8", source, work / "t.aig"))
        self.assertTrue(search.aig_failed)
        self.assertEqual((search.aig_failures, search.aig_error), (1, "no device"))
        rng = aigsearch.random.Random(1)
        self.assertTrue(all(not search.flow(rng, (100, 5)).startswith("aig:") for _ in range(200)))


    def test_cli_rejects_nonpositive_or_infinite_numbers(self):
        for extra in (["--time", "0"], ["--time", "-1"], ["--time", "inf"], ["--time", "nan"],
                      ["--time", "5", "--jobs", "0"], ["--time", "5", "--max-depth", "0"]):
            argv = ["in.aig", "out.aig", "--max-depth", "5", *extra]
            with self.subTest(extra=extra), patch("sys.stderr"), self.assertRaises(SystemExit) as stop:
                aigsearch.main(argv)
            self.assertEqual(stop.exception.code, 2)


if __name__ == "__main__":
    unittest.main()

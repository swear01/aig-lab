"""Submission diagnostics must not repair graph data or manufacture a passing verdict."""

import json
import sys
import time
from unittest.mock import patch

from bench import loop, run
from bench.verify import verify
from harness import audit, bridge
from harness.common import dump, read
from test_dev_runner import GRAPH, RunnerFixture


class FeedbackTests(RunnerFixture):
    def dispatch(self, graph, tool="submit", error=None, depth=1):
        root = self.root / "run"
        root.mkdir(exist_ok=True)
        if not (root / "task").exists():
            (root / "task").symlink_to(self.case)
        boot = "import sys; print('solver started',file=sys.stderr); "
        boot += error or f"sys.stdout.buffer.write({graph!r})"
        case = json.loads((self.case / "case.json").read_bytes())
        case["depth"] = depth
        cfg = dict(docker=[sys.executable, "-c", boot], name="fixture", deadline=time.monotonic() + 10,
                   truth=str(self.truth), case=case)
        with patch.object(bridge, "oom_kills", return_value=0), \
                patch.object(run, "container_state", return_value=dict(Running=True, Error="")):
            feedback = bridge.dispatch(root, cfg, dict(name=tool, arguments=dict(code="pass")), False)
        directory = sorted(root.glob("call-*/result.json"))[-1].parent
        event = read(directory / "result.json")
        audit.replay_call(directory, event, self.truth.read_bytes(), case)
        return feedback, directory, event, case

    def test_normalization_keeps_original_and_replays(self):
        raw = GRAPH + b"\r\n\n"
        with self.assertRaisesRegex(ValueError, "Extra blank line"):
            verify(raw, self.truth.read_bytes())
        answer, directory, event, case = self.dispatch(raw)
        self.assertEqual(answer["status"], "passed")
        self.assertIn("2 extra blank line(s) from line 6", answer["normalization"])
        self.assertEqual((directory / "candidate.raw").read_bytes(), raw)
        self.assertEqual((directory / "candidate.aiger").read_bytes(), GRAPH)
        # A forged raw artifact with a matching new digest must still fail replay.
        run.save(directory, "candidate.raw", GRAPH + b"debug\n", event)
        dump(directory / "result.json", event)
        with self.assertRaisesRegex(ValueError, "normalization differs"):
            audit.replay_call(directory, event, self.truth.read_bytes(), case)

    def test_only_redundant_complete_ascii_empty_lines(self):
        crlf = GRAPH.replace(b"\n", b"\r\n")
        self.assertEqual(loop.trim_aag_tail(crlf + b"\n\r\n"), crlf)
        for raw in (GRAPH, GRAPH[:-1], GRAPH + b" \n", GRAPH + b"\r\r\n",
                    b"aig 7 6 0 1 1\n14\n\n\n"):
            self.assertEqual(loop.trim_aag_tail(raw), raw)
        for tail in (b"\ni0 name\n", b"debug\n\n", b"\n2 4 6\n", b"\n" + GRAPH):
            self.assertEqual(self.dispatch(GRAPH + tail)[0]["status"], "invalid_candidate")
        self.assertEqual(self.dispatch(GRAPH + b"\n", depth=0)[0]["status"], "over_depth")
        inverted = GRAPH.replace(b"\n6\n", b"\n7\n")
        self.assertEqual(self.dispatch(inverted + b"\n")[0]["status"], "not_equivalent")

    def test_byte_range_error_keeps_traceback_and_failed_status(self):
        for tool, code in [("run_python", "bytes([256])"), ("submit", "bytearray().append(-1)")]:
            answer, _, _, _ = self.dispatch(b"", tool=tool, error=code)
            self.assertEqual(answer["status"], "solver_failed")
            self.assertIn("ValueError", answer["stderr"])
            self.assertIn("0..255 at traceback line 1", answer["hint"])
            self.assertIn("7-bit", answer["hint"])
        self.assertIsNone(bridge.byte_hint("ValueError: unrelated"))

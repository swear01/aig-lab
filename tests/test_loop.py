from contextlib import redirect_stdout
import io
import json
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

from bench import loop
from bench.run import docker_endpoint, image_id
from test_dev_runner import GRAPH, IMAGE, RunnerFixture


CORRECT = GRAPH.decode()
INVERTED = CORRECT.replace("\n6\n", "\n7\n")


class ExecutionTests(RunnerFixture):
    def test_cleanup_failure_keeps_original_diagnostic(self):
        cleanup = subprocess.CompletedProcess([], 1, stderr=b"daemon unavailable")
        with patch.object(loop.run, "checked"), patch.object(subprocess, "run", return_value=cleanup):
            with self.assertRaises(RuntimeError) as caught:
                with loop.run.container(["docker"], "fixture", float("inf"), "pass", []):
                    raise ValueError("original failure")
        self.assertIn("original failure", str(caught.exception))
        self.assertIn("daemon unavailable", str(caught.exception))

    def test_verifier_resource_exhaustion_is_undecided(self):
        (self.root / "task").symlink_to(self.case, target_is_directory=True)
        (self.root / "candidate.aiger").write_bytes(GRAPH)
        output = io.StringIO()
        with patch.object(loop.run.resource, "setrlimit"), patch.object(loop.run, "verify", side_effect=MemoryError):
            with patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(self.truth.read_bytes()))):
                with redirect_stdout(output):
                    loop.run.check_worker(self.root, "candidate")
        self.assertIn("undecided", json.loads(output.getvalue()))

    def test_stopped_container_is_infrastructure_failure(self):
        (self.root / "solver.py").write_text("pass")
        (self.root / "task").symlink_to(self.case, target_is_directory=True)
        with patch.object(loop.run, "container_state", return_value={"Running": False, "Error": ""}):
            with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 125)):
                with self.assertRaisesRegex(RuntimeError, "Docker exec failed"):
                    loop.submit(["docker"], "fixture", self.root, {}, b"", float("inf"), {})


class LoopTests(RunnerFixture):
    module = "bench.loop"

    @classmethod
    def setUpClass(cls):
        try:
            image_id(["docker", "--host", docker_endpoint()], IMAGE)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            raise unittest.SkipTest(f"Local Docker or {IMAGE} is unavailable")

    def run_pair(self, first, second, timeout=15):
        adapter = self.root / "adapter"
        adapter.write_text(f"""#!{sys.executable}
import json
from pathlib import Path
import sys

root = Path(__file__).parent
turn = 1 if (root / 'prompt-1').exists() else 0
(root / f'prompt-{{turn + 1}}').write_text(sys.stdin.read())
print(json.dumps({{"model": "fixture", "code": {[first, second]!r}[turn]}}))
""")
        adapter.chmod(0o700)
        marker = "private-outer-marker"
        (self.case / "history.txt").write_text(marker)
        output, report = self.run_cli("run", "--truth", self.truth, "--adapter", adapter,
                                      "--model", "fixture", "--timeout", timeout, "--turns", 2,
                                      env={**os.environ, "AIG_TEST_PRIVATE_MARKER": marker})
        self.assertEqual(report["status"], "passed")
        self.assertTrue(report["verdict"]["equivalent"])
        self.assertEqual((output / "candidate.aiger").read_bytes(), GRAPH)
        prompts = [(self.root / f"prompt-{turn}").read_text() for turn in (1, 2)]
        for prompt in prompts:
            self.assertNotIn(str(self.root), prompt)
            self.assertNotIn(marker, prompt)
        self.assertIn("remaining", prompts[1].lower())
        return prompts[1]

    def test_correct_tool_after_counterexample(self):
        first = f"""from pathlib import Path
from function import f
import runpy
assert f(3) == 1
tool = Path('/work/generator.py')
tool.write_text("graph = " + repr({INVERTED!r}))
print(runpy.run_path(str(tool))['graph'], end='')
"""
        second = r"""from pathlib import Path
import runpy
tool = Path('/work/generator.py')
tool.write_text(tool.read_text().replace(r'\n7\n', r'\n6\n'))
print(runpy.run_path(str(tool))['graph'], end='')
"""
        prompt = self.run_pair(first, second)
        self.assertIn("generator.py", prompt)
        self.assertIn("not_equivalent", prompt)
        self.assertRegex(prompt, r"counterexample\D+0\b")

    def test_later_wrong_candidate_preserves_pass(self):
        prompt = self.run_pair(f"print({CORRECT!r}, end='')", f"print({INVERTED!r}, end='')")
        self.assertIn("passed", prompt)

    def test_solver_exit_code_is_not_a_docker_failure(self):
        prompt = self.run_pair("raise SystemExit(125)", f"print({CORRECT!r}, end='')")
        self.assertIn("solver_failed", prompt)

    def test_empty_response_can_recover(self):
        prompt = self.run_pair("", f"print({CORRECT!r}, end='')")
        self.assertIn("No source received", prompt)
        report = json.loads((self.root / "run/run.json").read_text())
        self.assertEqual(report["turns"][0]["status"], "no_submission")
        self.assertEqual(report["best_turn"], 2)

    def test_later_timeout_preserves_pass(self):
        self.run_pair(f"print({CORRECT!r}, end='')", "import signal\nsignal.pause()", timeout=3)
        report = json.loads((self.root / "run/run.json").read_text())
        self.assertEqual(report["stop_reason"], "timeout")
        self.assertEqual(report["best_turn"], 1)
        self.assertEqual(report["turns"][-1]["status"], "timeout")

    def test_diagnostic_limit_stops_container_and_preserves_pass(self):
        self.run_pair(f"print({CORRECT!r}, end='')", "import sys\nsys.stderr.write('x' * (9 * 1024 * 1024))")
        report = json.loads((self.root / "run/run.json").read_text())
        self.assertEqual(report["stop_reason"], "output_limit")
        self.assertEqual(report["turns"][-1]["status"], "solver_failed")

    def test_model_mismatch_stops_before_execution(self):
        adapter = self.root / "adapter"
        adapter.write_text(f"""#!{sys.executable}
import json
print(json.dumps({{"model": "other", "code": "raise AssertionError()"}}))
""")
        adapter.chmod(0o700)
        output, report = self.run_cli("mismatch", "--adapter", adapter, "--model", "fixture",
                                      "--truth", self.truth, exit_code=2)
        self.assertEqual(report["status"], "infrastructure_error")
        self.assertEqual(report["turns"][0]["status"], "infrastructure_error")
        self.assertFalse((output / "turn-1/solver.py").exists())

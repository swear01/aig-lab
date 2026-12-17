import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from bench.run import docker_endpoint


ROOT = Path(__file__).resolve().parents[1]
IMAGE = "python:3.12-slim"
SMOKE = ROOT / "configs/resources/smoke.json"
# Experiment parameters are explicit CLI arguments; tests supply small fixtures.
FIXTURE_FLAGS = {"--timeout": "30", "--resources": str(SMOKE), "--image": IMAGE, "--turns": "2"}
GRAPH = b"aag 3 2 0 1 1\n2\n4\n6\n6 2 4\n"
TASK = "Compute AND of two bits, with x[0] first and x[1] second. Depth <= 1.\n"
FUNCTION = "def f(x):\n    return (x & 1) & (x >> 1)\n"


class RunnerFixture(unittest.TestCase):
    module = "bench.run"

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="aig-runner-test-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.case = self.root / "public"
        self.case.mkdir()
        (self.case / "task.txt").write_text(TASK)
        (self.case / "function.py").write_text(FUNCTION)
        (self.case / "case.json").write_text(json.dumps(dict(inputs=2, outputs=1, depth=1)))
        private = self.root / "private"
        private.mkdir()
        self.truth = private / "oracle.truth"
        self.truth.write_bytes(b"1000\n")

    def fixture_flags(self, args):
        if "--dry-run" in args:
            return []
        wanted = ("--timeout", "--resources", "--image", "--turns") if self.module == "bench.loop" \
            else ("--timeout",) + (("--resources", "--image") if "--solver" in args else ())
        return [item for flag in wanted if flag not in args for item in (flag, FIXTURE_FLAGS[flag])]

    def run_cli(self, name, *args, exit_code=0, env=None, fixtures=True):
        output = self.root / name
        args = [*map(str, args)]
        command = [sys.executable, "-m", self.module, str(self.case),
                   "--output", str(output), *args, *(self.fixture_flags(args) if fixtures else [])]
        result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True,
                                env=env, timeout=30)
        self.assertEqual(result.returncode, exit_code, result.stdout + result.stderr)
        return output, json.loads((output / "run.json").read_text())


class ReplayTests(RunnerFixture):
    def test_replay_unpacks_fields_low_bits_first(self):
        case = dict(inputs=3, outputs=3, depth=0, fields=[1, 2])
        (self.case / "case.json").write_text(json.dumps(case))
        (self.case / "task.txt").write_text("Move a=x[0] above the two bits of b=x[2:1].\n")
        (self.case / "function.py").write_text("def f(a, b):\n    return (a << 2) | b\n")
        self.truth.write_bytes(b"11001100\n11110000\n10101010\n")
        candidate = self.root / "permutation.aag"
        candidate.write_bytes(b"aag 3 3 0 3 0\n2\n4\n6\n4\n6\n2\n")
        _, report = self.run_cli("fields", "--truth", self.truth, "--candidate", candidate)
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["input_count"], 8)

    def test_dry_run_rejects_invalid_fields_and_unknown_keys(self):
        invalid = [
            dict(fields=[True, 1]), dict(fields=[0, 2]), dict(fields=[-1, 3]),
            dict(inputs=0, fields=[]), dict(fields=[1]), dict(fields=None),
            dict(fields=[1, 1], extra=True),
        ]
        for i, options in enumerate(invalid):
            with self.subTest(options=options):
                case = dict(inputs=2, outputs=1, depth=1)
                case.update(options)
                (self.case / "case.json").write_text(json.dumps(case))
                _, report = self.run_cli(f"invalid-{i}", "--dry-run", exit_code=2)
                self.assertEqual(report["status"], "infrastructure_error")

    def test_dry_run_stages_only_public_files(self):
        (self.case / "old-result.txt").write_text("private marker")
        output, report = self.run_cli("dry", "--dry-run")
        self.assertEqual(report["status"], "dry_run")
        self.assertTrue(report["versions"])
        self.assertEqual({path.name for path in (output / "task").iterdir()},
                         {"task.txt", "function.py", "case.json"})
        self.assertEqual((output / "task" / "task.txt").read_text(), TASK)
        self.assertEqual((output / "task" / "function.py").read_text(), FUNCTION)
        self.assertFalse((output / "candidate.aiger").exists())

    def test_checked_dry_run_matches_replay_and_preserves_existing_run(self):
        candidate = self.root / "fixture.aag"
        candidate.write_bytes(GRAPH)
        output, dry = self.run_cli("dry", "--dry-run", "--truth", self.truth)
        args = ("--truth", self.truth, "--candidate", candidate)
        _, replay = self.run_cli("replay", *args)
        self.assertEqual(dry["input_count"], 4)
        self.assertEqual(dry["truth_sha256"], hashlib.sha256(self.truth.read_bytes()).hexdigest())
        for name, digest in dry["artifacts"].items():
            self.assertEqual(digest, hashlib.sha256((output / name).read_bytes()).hexdigest())
            self.assertEqual(digest, replay["artifacts"][name])
        _, preserved = self.run_cli("dry", *args, exit_code=2)
        self.assertEqual(preserved, dry)
        self.assertFalse((output / "candidate.aiger").exists())

    def test_public_files_cannot_be_links_to_private_data(self):
        task = self.case / "task.txt"
        task.unlink()
        task.symlink_to(self.truth)
        output, report = self.run_cli("linked", "--dry-run", exit_code=2)
        self.assertEqual(report["status"], "infrastructure_error")
        self.assertFalse((output / "task/task.txt").exists())

    def test_replay_archives_exact_candidate_and_versions(self):
        candidate = self.root / "fixture.aag"
        candidate.write_bytes(GRAPH)
        args = ("--truth", self.truth, "--candidate", candidate)
        output, report = self.run_cli("first", *args)
        _, repeat = self.run_cli("repeat", *args)
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["verdict"],
                         dict(equivalent=True, ands=1, depth=1, counterexample=None))
        self.assertEqual((output / "candidate.aiger").read_bytes(), GRAPH)
        self.assertEqual(report["artifacts"]["candidate.aiger"],
                         hashlib.sha256(GRAPH).hexdigest())
        for module, name in (("run", "runner"), ("verify", "verifier")):
            source = (ROOT / "bench" / f"{module}.py").read_bytes()
            self.assertEqual(report["versions"][f"{name}_sha256"], hashlib.sha256(source).hexdigest())
        self.assertEqual(report["versions"], repeat["versions"])
        self.assertEqual(report["artifacts"], repeat["artifacts"])

    def test_replay_rejects_invalid_wrong_and_over_depth(self):
        cases = {
            "invalid_format": ("invalid_candidate", b"not a graph\n"),
            "wrong_width": ("invalid_candidate", b"aag 1 1 0 1 0\n2\n2\n"),
            "not_equivalent": ("not_equivalent", GRAPH.replace(b"\n6\n", b"\n7\n")),
            "over_depth": ("over_depth", b"aag 4 2 0 1 2\n2\n4\n8\n6 2 4\n8 6 6\n"),
        }
        for name, (status, graph) in cases.items():
            with self.subTest(name=name):
                candidate = self.root / f"{name}.aag"
                candidate.write_bytes(graph)
                _, report = self.run_cli(name, "--truth", self.truth,
                                         "--candidate", candidate, exit_code=1)
                self.assertEqual(report["status"], status)
                if status == "not_equivalent":
                    self.assertEqual(report["verdict"]["counterexample"], 0)
                if status == "over_depth":
                    self.assertTrue(report["verdict"]["equivalent"])
                    self.assertEqual(report["verdict"]["depth"], 2)

    def test_wrong_independent_truth_is_an_infrastructure_error(self):
        self.truth.write_bytes(b"0111\n")
        candidate = self.root / "fixture.aag"
        candidate.write_bytes(GRAPH)
        _, report = self.run_cli("wrong-truth", "--truth", self.truth,
                                 "--candidate", candidate, exit_code=2)
        self.assertEqual(report["status"], "infrastructure_error")
        self.assertIn("disagrees with private truth at input 0", report["error"])

    def test_invalid_function_reports_preflight_reason(self):
        (self.case / "function.py").write_text("f = None\n")
        _, report = self.run_cli("missing-f", "--truth", self.truth, "--dry-run", exit_code=2)
        self.assertIn("must define a callable f", report["error"])


@unittest.skipUnless(shutil.which("docker"), "Docker CLI is unavailable")
class EndpointTests(RunnerFixture):
    def test_docker_host_and_context_do_not_fall_back_to_default_socket(self):
        # An unavailable endpoint must fail before execution, even on a host with Docker.
        solver = self.root / "solver.py"
        solver.write_text("raise SystemExit(3)\n")
        config = self.root / "config"
        config.mkdir()
        env = dict(os.environ, DOCKER_CONFIG=str(config))
        env.pop("DOCKER_CONTEXT", None)
        env.pop("DOCKER_HOST", None)
        endpoint = "unix://" + str(self.root / "unavailable.sock")
        subprocess.run(["docker", "context", "create", "fixture", "--docker", f"host={endpoint}"],
                       env=env, capture_output=True, check=True, timeout=5)
        settings = {"host": {"DOCKER_HOST": endpoint}, "context": {"DOCKER_CONTEXT": "fixture"}}
        for name, setting in settings.items():
            with self.subTest(name=name):
                _, report = self.run_cli(name, "--solver", solver, "--truth", self.truth,
                                         env={**env, **setting}, exit_code=2)
                self.assertEqual(report["status"], "infrastructure_error")
                self.assertEqual(report["docker_endpoint"], endpoint)


class ContainerTests(RunnerFixture):
    @classmethod
    def setUpClass(cls):
        try:
            cls.endpoint = docker_endpoint()
            image = subprocess.run(["docker", "--host", cls.endpoint, "image", "inspect",
                                    "--format", "{{.Id}}", IMAGE],
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   timeout=5, text=True)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            raise unittest.SkipTest("A local Docker endpoint is unavailable")
        if image.returncode:
            raise unittest.SkipTest(f"Docker or local image {IMAGE} is unavailable")
        cls.image_id = image.stdout.strip()

    def run_solver(self, name, program, timeout=10, exit_code=0):
        solver = self.root / f"{name}.py"
        solver.write_text(program)
        config = self.root / "docker-config"
        config.mkdir(exist_ok=True)
        (config / "config.json").write_text(json.dumps({
            "proxies": {"default": {"httpProxy": "http://private-marker.invalid"}}
        }))
        env = dict(os.environ, DOCKER_CONFIG=str(config), DOCKER_HOST=self.endpoint,
                   AIG_TEST_PRIVATE_MARKER="synthetic-secret")
        env.pop("DOCKER_CONTEXT", None)
        return self.run_cli(name, "--truth", self.truth, "--image", self.image_id,
                            "--timeout", timeout, "--solver", solver, exit_code=exit_code,
                            env=env)

    def test_private_data_and_previous_workspace_stay_outside(self):
        old_marker = "old-workspace-marker"
        first, report = self.run_solver(
            "first", f"from pathlib import Path\nPath('/work/{old_marker}').touch()\n"
                     f"print({GRAPH.decode()!r}, end='')\n")
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["versions"]["image_id"], self.image_id)
        self.assertEqual(report["docker_endpoint"], self.endpoint)
        old_outer_result = first / "candidate.aiger"
        self.assertTrue(old_outer_result.is_file())
        (self.case / "history.txt").write_text("old result marker")

        output, report = self.run_solver(
            "fresh",
            f"""\
import os
from pathlib import Path
import runpy
import socket
from function import f

assert not Path({str(self.truth)!r}).exists()
assert not Path({str(old_outer_result)!r}).exists()
assert not Path('/work/{old_marker}').exists()
assert not Path('/var/run/docker.sock').exists()
assert 'AIG_TEST_PRIVATE_MARKER' not in os.environ
assert all('private-marker.invalid' not in value for value in os.environ.values())
assert {str(self.root)!r} not in Path('/proc/self/mountinfo').read_text()
assert set(name for _, name in socket.if_nameindex()) <= {{'lo'}}
task = Path('/task')
assert {{p.name for p in task.iterdir()}} == {{'task.txt', 'function.py', 'case.json'}}
assert (task / 'task.txt').read_text() == {TASK!r}
assert [f(x) for x in range(4)] == [0, 0, 0, 1]
(task / 'case.json').write_text('{{"depth": 0}}')

tool = Path('/work/tool.py')
tool.write_text('graph = None\\n')
tool.write_text('graph = ' + repr({GRAPH.decode()!r}) + '\\n')
print(runpy.run_path(str(tool))['graph'], end='')
""")
        self.assertEqual(report["status"], "passed")
        self.assertEqual((output / "task/case.json").read_bytes(), (self.case / "case.json").read_bytes())

    def test_timeout_discards_a_candidate_printed_before_exit(self):
        output, report = self.run_solver(
            "timeout", f"import sys, threading\nprint('started', file=sys.stderr, flush=True)\n"
                       f"print({GRAPH.decode()!r}, end='', flush=True)\n"
                       "threading.Event().wait()\n",
            timeout=3, exit_code=1)
        self.assertEqual(report["status"], "timeout")
        self.assertIsNone(report.get("verdict"))
        self.assertEqual((output / "solver.stderr").read_text(), "started\n")
        self.assertFalse((output / "candidate.aiger").exists())

    def test_solver_output_size_is_bounded(self):
        # The attached Docker CLI should be the only external executable needed.
        (self.root / "docker").symlink_to(shutil.which("docker"))
        solver = self.root / "too-large.py"
        solver.write_text("print('x' * (9 * 1024 * 1024))\n")
        output, report = self.run_cli("too-large", "--truth", self.truth, "--image", self.image_id,
                                      "--solver", solver, exit_code=1,
                                      env={**os.environ, "PATH": str(self.root)})
        self.assertEqual(report["status"], "invalid_candidate")
        self.assertFalse((output / "candidate.aiger").exists())

    def test_container_limits_come_from_the_resource_profile(self):
        profile = json.loads(SMOKE.read_text())
        _, report = self.run_solver("limits", f"""\
from pathlib import Path
cg = Path('/sys/fs/cgroup')
assert int((cg / 'memory.max').read_text()) == {profile['memory_mib']} * 1024 * 1024
assert int((cg / 'pids.max').read_text()) == {profile['pids']}
quota, period = (cg / 'cpu.max').read_text().split()
assert int(quota) == {profile['cpus']} * int(period)
print({GRAPH.decode()!r}, end='')
""")
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["resources"]["profile"], profile)
        self.assertEqual(report["resources"]["sha256"], hashlib.sha256(SMOKE.read_bytes()).hexdigest())

    def test_solver_requires_explicit_image_and_resources(self):
        solver = self.root / "solver.py"
        solver.write_text("pass\n")
        command = [sys.executable, "-m", "bench.run", str(self.case), "--output", str(self.root / "x"),
                   "--truth", str(self.truth), "--timeout", "5", "--solver", str(solver)]
        result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 2)
        self.assertIn("--image and --resources", result.stderr)

    def test_solver_failure_has_no_verdict(self):
        _, report = self.run_solver("failed", "raise SystemExit(3)\n", exit_code=1)
        self.assertEqual(report["status"], "solver_failed")
        self.assertIsNone(report.get("verdict"))

    def test_solver_diagnostics_overflow_is_a_solver_failure(self):
        _, report = self.run_solver("noisy", "import sys\nsys.stderr.write('x' * (9 * 1024 * 1024))\n",
                                    exit_code=1)
        self.assertEqual(report["status"], "solver_failed")

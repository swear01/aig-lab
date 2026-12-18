"""Exercise the bridge and model protocol without a model or Docker daemon."""

import fcntl
import json
import os
import select
import signal
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from harness import adapters, bridge
from harness.common import dump, read


class AdapterTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.out = Path(temp.name) / "private-label"
        self.out.mkdir()
        self.spec = dict(adapter="pi", provider="provider", model="test", effort="requested",
                         allowed_responses=["vendor/served"])
        self.cfg = dict(key="alias", model=self.spec, children=3, deadline=time.monotonic() + 10)

    def test_commands(self):
        cmd = adapters.command(self.cfg, self.out)
        for name, value in (("--model", "test"), ("--provider", "provider"), ("--thinking", "requested")):
            self.assertEqual(cmd[cmd.index(name) + 1], value)
        self.assertIn("--no-context-files", cmd)
        self.assertIn("--no-session", cmd)
        self.spec["adapter"] = "claude"
        cmd = adapters.command(self.cfg, self.out, child=True)
        self.assertIn("--restricted", cmd)
        self.assertIn("--no-session-persistence", cmd)
        self.assertNotIn("delegate", cmd[cmd.index("--allowedTools") + 1])
        self.spec["allowed_responses"] = ["FaBlE"]
        with self.assertRaises(ValueError):
            adapters.command(self.cfg, self.out, child=True)

    def test_delegate_manifest(self):
        for slots, child, names in [(3, True, []), (0, False, []), (3, False, ["task", "task2", "task3"])]:
            self.cfg["children"] = slots
            env = adapters.tools_env(self.cfg, self.out, child)
            request = {"jsonrpc": "2.0", "method": "tools/list", "id": 1}
            result = subprocess.check_output(
                [sys.executable, str(adapters.HERE / "mcp.py")], input=json.dumps(request).encode(),
                env=dict(os.environ, **env))
            tools = {t["name"]: t["inputSchema"] for t in json.loads(result)["result"]["tools"]}
            self.assertEqual(list(tools), adapters.tool_names(self.cfg, child))
            if names:
                self.assertEqual(list(tools["delegate"]["properties"]), names)

    def test_model_checks(self):
        msg = dict(role="assistant", model="test", responseModel="vendor/served",
                   thinkingLevel="requested", stopReason="stop")
        report = dict(messages=[], child=True)
        event = dict(type="message_end", message=msg)
        adapters.capture(event, self.cfg, report)
        self.assertEqual(report["messages"][0]["model"], "vendor/served")
        for fields in (dict(responseModel="other/served"), dict(thinkingLevel="wrong")):
            with self.assertRaises(RuntimeError):
                adapters.capture(dict(event, message=dict(msg, **fields)), self.cfg, report)
        self.spec["adapter"] = "claude"
        with self.assertRaises(RuntimeError):
            adapters.capture(dict(type="system", subtype="init", model="test", tools=["shell"]),
                             self.cfg, report)

    def test_wrong_response_halts(self):
        dump(self.out / "config.json", self.cfg)
        event = dict(type="message_end", message=dict(role="assistant", model="unexpected"))
        cli = [sys.executable, "-c", f"print({json.dumps(event)!r})"]
        with patch.object(adapters, "command", return_value=cli):
            result = adapters.harness(self.out, "public", self.cfg["deadline"])
        self.assertIn("unexpected served model", result["failure"])
        self.assertTrue((self.out / "infra_error").exists())

    def test_claude_background_title_request_disabled(self):
        dump(self.out / "config.json", self.cfg)
        seen = self.out / "env.txt"
        script = "import os, sys; open(sys.argv[1], 'w').write(os.environ['CLAUDE_CODE_DISABLE_TERMINAL_TITLE'])"
        with patch.object(adapters, "command", return_value=[sys.executable, "-c", script, str(seen)]):
            adapters.harness(self.out, "public", self.cfg["deadline"])
        self.assertEqual(seen.read_text(), "1")

    def test_adapter_timeout_is_not_infrastructure_failure(self):
        dump(self.out / "config.json", self.cfg)
        cli = [sys.executable, "-c", "import signal; signal.pause()"]
        with patch.object(adapters, "command", return_value=cli):
            result = adapters.harness(self.out, "public", time.monotonic() + 0.1)
        self.assertTrue(result["timeout"])
        self.assertFalse((self.out / "infra_error").exists())

    def test_delegation_limit_and_nesting(self):
        self.cfg["children"] = 1
        call = dict(name="delegate", arguments={"task": "do it"})
        with (self.out / "child-0.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(bridge.dispatch(self.out, self.cfg, call, False)["status"], "busy")
        self.assertEqual(bridge.dispatch(self.out, self.cfg, call, True)["status"], "tool_error")
        call["arguments"]["task2"] = "more"
        self.assertEqual(bridge.dispatch(self.out, self.cfg, call, False)["status"], "tool_error")

    def test_solver_and_exec_failures(self):
        task = self.out / "task"
        task.mkdir()
        for name in ("case.json", "function.py", "task.txt"):
            (task / name).touch()
        truth = self.out / "fixture"
        truth.touch()
        self.cfg.update(name="container", case={}, truth=str(truth))
        for started, status in [(True, "solver_failed"), (False, "infrastructure_error")]:
            for tool in ("submit", "run_python"):
                with self.subTest(started=started, tool=tool):
                    marker = self.out / "infra_error"
                    marker.unlink(missing_ok=True)
                    boot = "import sys; "
                    if started:
                        boot += "print('solver started', file=sys.stderr); "
                    else:
                        boot += "print('OCI runtime exec failed: Resource temporarily unavailable'); "
                    self.cfg["docker"] = [sys.executable, "-c", boot + "sys.exit(1)"]
                    payload = dict(name=tool, arguments=dict(code="pass"))
                    state = dict(Running=True, Error="", OOMKilled=False)
                    with patch.object(bridge.run, "container_state", return_value=state):
                        answer = bridge.dispatch(self.out, self.cfg, payload, child=False)
                    self.assertEqual(answer["status"], status)
                    self.assertEqual(marker.exists(), not started)
                    self.assertNotIn("OCI", json.dumps(answer))
                    event = read(sorted(self.out.glob("call-*/result.json"))[-1])
                    self.assertEqual(event["status"], status)

    def test_live_mcp_pipe(self):
        env = adapters.tools_env(self.cfg, self.out, False)
        with subprocess.Popen([sys.executable, str(adapters.HERE / "mcp.py")],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              env=dict(os.environ, **env)) as server:
            try:
                for request in (1, 2):
                    data = dict(jsonrpc="2.0", method="ping", id=request)
                    server.stdin.write(json.dumps(data).encode() + b"\n")
                    server.stdin.flush()
                    self.assertTrue(select.select([server.stdout], [], [], 5)[0])
                    self.assertEqual(json.loads(server.stdout.readline())["id"], request)
            finally:
                server.terminate()

    def test_failed_helper_reaps_sibling(self):
        def fake_helper(out, cfg, folder, task, index):
            if task == "fail":
                raise SystemExit(1)
            signal.pause()

        ctx = bridge.multiprocessing.get_context("fork")
        before = set(ctx.active_children())
        with patch.object(bridge, "helper", fake_helper), self.assertRaisesRegex(RuntimeError, "helper failed"):
            bridge.delegate(self.out, self.cfg, self.out, {"task": "wait", "task2": "fail"}, {"child": False})
        self.assertEqual(set(ctx.active_children()), before)

    def _client_tree(self, timeout):
        # The fake model and its descendant both keep this FIFO open. EOF proves
        # both have exited, even when an orphan is still awaiting reaping by init.
        fifo = self.out / "live"
        os.mkfifo(fifo)
        fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, fd)
        self.cfg.update(tool_info="offline")
        dump(self.out / "config.json", self.cfg)
        task = self.out / "task"
        task.mkdir()
        for name in ("case.json", "function.py", "task.txt"):
            (task / name).touch()
        cli = [sys.executable, "-c", """
import os, signal, sys
sys.stdin.read()
timeout = sys.argv[2] == "True"
if timeout:
    # Simulate a root client whose helper is in another group of its session.
    if os.fork():
        signal.pause()
    os.setpgrp()
hold = os.open(sys.argv[1], os.O_WRONLY)
if not os.fork():
    signal.alarm(8)
    signal.pause()
    sys.exit()
signal.alarm(8)
os.write(hold, b"ready")
if not timeout:
    worker = os.getppid()
    if worker > 1 and worker == os.getpgrp():
        os.kill(worker, signal.SIGKILL)
signal.pause()
""", str(fifo), str(timeout)]
        with patch.object(adapters, "command", return_value=cli):
            if timeout:
                result = adapters.harness(self.out, "public", time.monotonic() + 1)
                self.assertTrue(result["timeout"])
            else:
                with self.assertRaisesRegex(RuntimeError, "helper failed"):
                    bridge.delegate(self.out, self.cfg, self.out, {"task": "test"}, {"child": False})
        self.assertEqual(os.read(fd, 5), b"ready")
        self.assertTrue(select.select([fd], [], [], 2)[0], "model process still running")
        self.assertEqual(os.read(fd, 1), b"")

    def test_sigkilled_helper_reaps_its_client_group(self):
        self._client_tree(timeout=False)

    def test_root_timeout_reaps_other_groups_in_its_session(self):
        self._client_tree(timeout=True)

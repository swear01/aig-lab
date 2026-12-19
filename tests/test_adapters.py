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
from harness.common import ROOT, dump, read


class AdapterTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.out = Path(temp.name) / "private-label"
        self.out.mkdir()
        self.spec = dict(adapter="pi", provider="provider", model="test", effort="requested",
                         allowed_responses=["vendor/served"])
        self.cfg = dict(key="alias", model=self.spec, children=3, deadline=time.monotonic() + 10,
                        provider_retry=dict(max_retries=3, base_delay_ms=2000),
                        environment=read(ROOT / "configs/versions/e0/environment.json"))
        # A stand-in for the operator's pi agent directory.
        self.agent = Path(temp.name) / "agent"
        self.agent.mkdir()
        (self.agent / "auth.json").write_text("{}")
        (self.agent / "settings.json").write_text(json.dumps(dict(
            transport="sse", theme="dark", packages=["npm:x"],
            retry=dict(maxRetries=6, provider=dict(maxRetries=6, timeoutMs=5)))))
        patcher = patch.dict(os.environ, PI_CODING_AGENT_DIR=str(self.agent))
        patcher.start()
        self.addCleanup(patcher.stop)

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

    def test_claude_init_must_show_no_outside_context(self):
        self.spec["adapter"] = "claude"
        report = dict(messages=[], child=True)
        builtin = dict(name="cc-plugin-x", path="builtin", source="cc-plugin-x@builtin")
        init = dict(type="system", subtype="init", model="test",
                    tools=["mcp__lab__" + t for t in adapters.tool_names(self.cfg, True)],
                    skills=[], slash_commands=[], plugins=[builtin], agents=["claude"], apiKeySource="none",
                    additional_directories=[])
        adapters.capture(init, self.cfg, report)
        self.assertEqual(report["isolation"]["plugins"], [builtin])
        user = dict(name="mine", path="/home/x/.claude/plugins/mine", source="mine@market")
        for fields in (dict(skills=["s"]), dict(slash_commands=["c"]), dict(plugins=[builtin, user]),
                       dict(skills=None), dict(slash_commands=None), dict(plugins=None), dict(plugins=["x"]),
                       dict(plugins=[dict(builtin, source=None)])):
            with self.subTest(fields=fields), self.assertRaisesRegex(RuntimeError, "outside context"):
                adapters.capture(dict(init, **fields), self.cfg, dict(messages=[], child=True))

    def test_api_billing_uses_key_helper(self):
        self.spec.update(adapter="claude", billing="api", billing_effective="api",
                         api=dict(key_env="KEY_ENV", expected_org="org"))
        args = adapters.command(self.cfg, self.out)
        settings = json.loads(args[args.index("--settings") + 1])
        self.assertEqual(settings, {"apiKeyHelper": "printenv KEY_ENV"})
        init = dict(type="system", subtype="init", model="test",
                    tools=["mcp__lab__" + t for t in adapters.tool_names(self.cfg, True)],
                    skills=[], slash_commands=[], plugins=[], apiKeySource="none")
        with self.assertRaisesRegex(RuntimeError, "API key source"):
            adapters.capture(init, self.cfg, dict(messages=[], child=True))
        report = dict(messages=[], child=True)
        adapters.capture(dict(init, apiKeySource="apiKeyHelper"), self.cfg, report)
        self.assertEqual(report["api_key_source"], "apiKeyHelper")
        self.spec["billing_effective"] = "subscription"
        self.assertNotIn("--settings", adapters.command(self.cfg, self.out))

    def test_pi_api_billing_uses_api_provider_and_key_command(self):
        self.spec.update(billing="api", billing_effective="api",
                         api=dict(provider="openai", key_env="KEY_ENV", expected_org="org"))
        args = adapters.command(self.cfg, self.out)
        self.assertEqual(args[args.index("--provider") + 1], "openai")
        dest = Path(tempfile.mkdtemp(dir=self.out.parent))
        adapters.pi_agent_dir(self.cfg, dest)
        self.assertFalse((dest / "auth.json").is_symlink())
        self.assertEqual(read(dest / "auth.json"), {"openai": dict(type="api_key", key="!printenv KEY_ENV")})

    def retry_events(self, *steps):
        """Feed pi events: "blocked"/"other" end a request with that error, "ok" succeeds,
        "retry" starts a retry, "retried"/"gave_up" end one."""
        report = dict(messages=[], child=True, provider_retries=[])
        ok = dict(role="assistant", model="test", responseModel="vendor/served",
                  thinkingLevel="requested", stopReason="stop")
        errors = dict(blocked="Codex error: Request blocked." + adapters.PI_RETRY_MARK,
                      other="Codex error: something else.")
        attempt = 0
        for step in steps:
            if step in errors:
                event = dict(type="message_end", message=dict(ok, stopReason="error", errorMessage=errors[step]))
            elif step == "ok":
                event = dict(type="message_end", message=ok)
            elif step == "retry":
                attempt += 1
                event = dict(type="auto_retry_start", attempt=attempt, maxAttempts=3,
                             delayMs=2000 * 2 ** (attempt - 1), errorMessage=errors["blocked"])
            else:
                event = dict(type="auto_retry_end", success=step == "retried", attempt=attempt,
                             **({} if step == "retried" else dict(finalError=errors["blocked"])))
            adapters.capture(event, self.cfg, report)
        return report

    def test_retry_success_clears_only_its_error(self):
        report = self.retry_events("blocked", "retry", "blocked", "retry", "ok", "retried")
        self.assertNotIn("error", report)
        self.assertEqual([(r["event"], r["attempt"]) for r in report["provider_retries"]],
                         [("start", 1), ("start", 2), ("end", 2)])
        self.assertEqual(report["provider_retries"][0]["error"], "Codex error: Request blocked.")
        self.assertEqual([r.get("delay_ms") for r in report["provider_retries"]], [2000, 4000, None])

    def test_retry_exhausted_keeps_error(self):
        report = self.retry_events("blocked", "retry", "blocked", "retry", "blocked", "retry",
                                   "blocked", "gave_up")
        self.assertEqual(report["error"], "Codex error: Request blocked.")
        self.assertFalse(report["provider_retries"][-1]["success"])

    def test_error_after_successful_retry_is_kept(self):
        report = self.retry_events("blocked", "retry", "ok", "retried", "other")
        self.assertEqual(report["error"], "Codex error: something else.")
        report = self.retry_events("blocked", "retry", "other", "gave_up")
        self.assertEqual(report["error"], "Codex error: something else.")
        self.assertEqual(self.retry_events("other")["error"], "Codex error: something else.")

    def test_claude_retry_events(self):
        self.spec["adapter"] = "claude"
        report = dict(messages=[], child=True, provider_retries=[])
        adapters.capture(dict(type="system", subtype="api_retry", attempt=1, max_retries=3,
                              retry_delay_ms=540, error_status=529, error="overloaded"), self.cfg, report)
        self.assertEqual(report["provider_retries"][0]["max_attempts"], 3)
        self.assertEqual(report["provider_retries"][0]["error"], "529 overloaded")
        adapters.capture(dict(type="assistant", message=dict(model="vendor/served", content=[])),
                         self.cfg, report)
        self.assertEqual(report["provider_retries"][-1], dict(report["provider_retries"][-1], event="end", success=True))
        adapters.capture(dict(type="system", subtype="api_retry", attempt=1, max_retries=3), self.cfg, report)
        adapters.capture(dict(type="result", is_error=True), self.cfg, report)
        self.assertEqual([r["event"] for r in report["provider_retries"]], ["start", "end", "start", "end"])
        self.assertFalse(report["provider_retries"][-1]["success"])

    def test_pi_agent_dir(self):
        dest = Path(tempfile.mkdtemp(dir=self.out.parent))
        settings = adapters.pi_agent_dir(self.cfg, dest)
        self.assertEqual(settings, dict(transport="sse", retry=dict(
            enabled=True, maxRetries=3, baseDelayMs=2000, provider=dict(timeoutMs=5, maxRetries=0))))
        self.assertEqual(read(dest / "settings.json"), settings)
        self.assertEqual(sorted(p.name for p in dest.iterdir()), ["auth.json", "settings.json"])
        self.assertEqual((dest / "auth.json").readlink(), self.agent / "auth.json")

    def test_auto_compact_limit(self):
        self.assertIsNone(adapters.auto_compact(None, self.spec))
        self.assertEqual(adapters.auto_compact(400000, dict(context_window=1000000)),
                         dict(limit=400000, context_window=1000000, override=True))
        self.assertEqual(adapters.auto_compact(400000, dict(context_window=272000)),
                         dict(limit=272000, context_window=272000, override=False))
        dest = Path(tempfile.mkdtemp(dir=self.out.parent))
        cfg = dict(self.cfg, auto_compact_tokens=400000, model=dict(self.spec, context_window=1000000))
        self.assertEqual(adapters.pi_agent_dir(cfg, dest)["compaction"], dict(enabled=True, reserveTokens=600000))
        dest = Path(tempfile.mkdtemp(dir=self.out.parent))
        cfg = dict(cfg, model=dict(self.spec, context_window=272000))
        self.assertNotIn("compaction", adapters.pi_agent_dir(cfg, dest))

    def test_claude_compact_window_env(self):
        self.spec.update(adapter="claude", context_window=1000000)
        dump(self.out / "config.json", dict(self.cfg, auto_compact_tokens=400000))
        script = ("import os, sys; print(__import__('json').dumps(dict(type='result', subtype='success', "
                  "result=os.environ.get('CLAUDE_CODE_AUTO_COMPACT_WINDOW', ''))))")
        with patch.dict(os.environ, CLAUDE_AUTOCOMPACT_PCT_OVERRIDE="50"), \
                patch.object(adapters, "command", return_value=[sys.executable, "-c", script]):
            result = adapters.harness(self.out, "public", self.cfg["deadline"])
        self.assertEqual(result["text"], "400000")
        self.assertEqual(result["client_env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"], "400000")
        self.assertNotIn("CLAUDE_AUTOCOMPACT_PCT_OVERRIDE", result["client_env"])

    def test_pi_run_uses_private_agent_dir(self):
        dump(self.out / "config.json", self.cfg)
        script = ("import json, os, pathlib, sys; d = pathlib.Path(os.environ['PI_CODING_AGENT_DIR']);"
                  "pathlib.Path(sys.argv[1]).write_text(json.dumps([str(d), sorted(p.name for p in d.iterdir()),"
                  " json.loads((d / 'settings.json').read_text())]))")
        seen = self.out.parent / "seen.json"
        with patch.object(adapters, "command", return_value=[sys.executable, "-c", script, str(seen)]):
            result = adapters.harness(self.out, "public", self.cfg["deadline"])
        agent, names, settings = json.loads(seen.read_text())
        self.assertEqual(names, ["auth.json", "settings.json"])
        self.assertEqual(settings, result["pi_settings"])
        self.assertFalse(Path(agent).exists())
        self.assertFalse(Path(agent).is_relative_to(self.out))
        self.assertFalse(any(p.name == "auth.json" for p in self.out.rglob("*")))

    def test_wrong_response_halts(self):
        dump(self.out / "config.json", self.cfg)
        event = dict(type="message_end", message=dict(role="assistant", model="unexpected"))
        cli = [sys.executable, "-c", f"print({json.dumps(event)!r})"]
        with patch.object(adapters, "command", return_value=cli):
            result = adapters.harness(self.out, "public", self.cfg["deadline"])
        self.assertIn("unexpected served model: 'unexpected'", result["failure"])
        self.assertTrue((self.out / "infra_error").exists())

    def test_claude_unexpected_assistant_names_model(self):
        self.spec["adapter"] = "claude"
        report = dict(messages=[], provider_retries=[], child=False)
        event = dict(type="assistant", message=dict(model="other-model", content=[]))
        with self.assertRaisesRegex(RuntimeError, "unexpected assistant: 'other-model'"):
            adapters.capture(event, self.cfg, report)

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
                    with patch.object(bridge.run, "container_state", return_value=state), \
                            patch.object(bridge, "oom_kills", return_value=0):
                        answer = bridge.dispatch(self.out, self.cfg, payload, child=False)
                    self.assertEqual(answer["status"], status)
                    self.assertEqual(marker.exists(), not started)
                    self.assertNotIn("OCI", json.dumps(answer))
                    event = read(sorted(self.out.glob("call-*/result.json"))[-1])
                    self.assertEqual(event["status"], status)

    def test_oom_kill_count_is_read_from_the_container_cgroup(self):
        with patch.object(bridge.run, "checked") as checked:
            checked.return_value.stdout = b"low 0\nmax 4\noom 2\noom_kill 3\n"
            self.assertEqual(bridge.oom_kills(["docker"], "box", time.monotonic() + 5), 3)
        self.assertEqual(checked.call_args.args[0],
                         ["docker", "exec", "box", "cat", "/sys/fs/cgroup/memory.events"])

    def test_unreadable_oom_count_is_recorded_not_raised(self):
        event = {}
        with patch.object(bridge, "oom_kills", side_effect=RuntimeError("docker exited 137")):
            self.assertFalse(bridge.killed_for_memory(["docker"], "box", 0, 0, event))
        self.assertEqual(event, {"oom_kill_unreadable": True})

    def test_memory_exhaustion_is_model_result_outside_smoke(self):
        task = self.out / "task"
        task.mkdir()
        for name in ("case.json", "function.py", "task.txt"):
            (task / name).touch()
        boot = "import sys; print('solver started', file=sys.stderr); print('MemoryError', file=sys.stderr); sys.exit(1)"
        self.cfg.update(name="container", case={}, docker=[sys.executable, "-c", boot])
        payload = dict(name="run_python", arguments=dict(code="pass"))
        for smoke, oom, status in [(False, False, "solver_failed"), (False, True, "solver_failed"),
                                   (True, False, "solver_failed"), (True, True, "solver_failed")]:
            with self.subTest(smoke=smoke, oom=oom):
                marker = self.out / "infra_error"
                marker.unlink(missing_ok=True)
                self.cfg["smoke"] = smoke
                state = dict(Running=True, Error="", OOMKilled=oom)
                with patch.object(bridge.run, "container_state", return_value=state), \
                        patch.object(bridge, "oom_kills", return_value=0):
                    answer = bridge.dispatch(self.out, self.cfg, payload, child=False)
                self.assertEqual(answer["status"], status)
                self.assertFalse(marker.exists())
                event = read(sorted(self.out.glob("call-*/result.json"))[-1])
                self.assertEqual(event.get("memory_exhausted"), True)
        self.cfg["smoke"] = False
        # Killed without a diagnostic: marked only if oom_kill rose during this call and it died by SIGKILL.
        # OOMKilled stays set after an earlier kill, so a later SIGKILL (for example a timeout) is not marked.
        quiet = "import sys; print('solver started', file=sys.stderr); sys.exit({})"
        state = dict(Running=True, Error="", OOMKilled=True)

        def killed(docker, name, folder, case, truth, deadline, event):
            (folder / "candidate.aiger").write_bytes(b"")
            (folder / "solver.stderr").write_bytes(b"solver started\n")
            event["exit_code"] = 137
            return "solver_failed"

        self.cfg["truth"] = str(self.out / "truth")
        (self.out / "truth").write_bytes(b"")
        for tool, code, counts, marked in [("run_python", 137, (0, 1), True), ("run_python", 137, (1, 1), None),
                                           ("run_python", 1, (0, 1), None), ("submit", 137, (0, 1), True),
                                           ("submit", 137, (1, 1), None)]:
            with self.subTest(tool=tool, code=code, counts=counts):
                self.cfg["docker"] = [sys.executable, "-c", quiet.format(code)]
                with patch.object(bridge.run, "container_state", return_value=state), \
                        patch.object(bridge.loop, "submit", killed), \
                        patch.object(bridge, "oom_kills", side_effect=counts):
                    answer = bridge.dispatch(self.out, self.cfg, dict(name=tool, arguments=dict(code="pass")),
                                             child=False)
                self.assertEqual(answer["status"], "solver_failed")
                event = read(sorted(self.out.glob("call-*/result.json"))[-1])
                self.assertEqual(event.get("memory_exhausted"), marked)
        # A container that is gone is still an infrastructure failure, in the smoke as well.
        for smoke in (False, True):
            self.cfg["smoke"] = smoke
            (self.out / "infra_error").unlink(missing_ok=True)
            with patch.object(bridge.run, "container_state", return_value=dict(Running=False, Error="", OOMKilled=True)), \
                    patch.object(bridge, "oom_kills", return_value=0):
                self.assertEqual(bridge.dispatch(self.out, self.cfg, payload, child=False)["status"], "infrastructure_error")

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
        self.cfg["environment"] = dict(self.cfg["environment"], tool_info="offline")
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

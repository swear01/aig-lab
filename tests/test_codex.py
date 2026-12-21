"""Replay the Codex CLI stdio protocol without a model or a Docker daemon."""

from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from harness import adapters, codex
from harness.common import ROOT, load_config


class CodexTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.cfg, _ = load_config(ROOT / "configs/batches/e3-astra.json")
        self.cfg["model"] = dict(self.cfg["models"]["astra"], billing_effective="subscription")
        self.report = dict(messages=[], provider_retries=[], provider_retry=self.cfg["provider_retry"])
        self.thread = dict(thread=dict(id="thread"), isolatedDynamicTools=True, instructionSources=[],
                           model=self.cfg["model"]["model"], modelProvider="openai", reasoningEffort="high")
        self.env = adapters.tools_env(self.cfg, self.root, False)
        self.auth = "chatgpt"
        self.total = dict(inputTokens=40, cachedInputTokens=10, cacheWriteInputTokens=5,
                          outputTokens=10, totalTokens=50, reasoningOutputTokens=3)
        self.usage = dict(method="thread/tokenUsage/updated", params=dict(tokenUsage=dict(total=self.total)))
        self.end = dict(method="turn/completed", params=dict(turn=dict(id="turn", status="completed")))

    def solve(self, *events, before_thread=(), before_turn=()):
        init = [dict(id=1, result={}), dict(id=2, result=dict(account=dict(type=self.auth))),
                *before_thread, dict(id=3, result=self.thread), *before_turn,
                dict(id=4, result=dict(turn=dict(id="turn")))]
        lines = [json.dumps(msg).encode() + b"\n" for msg in (*init, *events)]
        proc = Mock(stdin=BytesIO(), stdout=BytesIO(b"".join(lines)))
        codex.solve(proc, self.cfg, "fixture", self.report, self.root / "metrics.json", self.env, Mock())
        return [json.loads(line) for line in proc.stdin.getvalue().splitlines()]

    def test_registered_research_model_interface_without_model_calls(self):
        from harness.research_runtime import CONFIG, environment
        from harness.common import read
        cfg, _ = load_config(CONFIG / "batch.json", research_order=["fixture"])
        model = dict(cfg["models"]["astra"], billing_effective="subscription")
        self.thread["reasoningEffort"] = model["effort"]
        system = read(CONFIG / "plan.json")["system"]
        for role in ("inner", "outer"):
            self.cfg = dict(cfg, model=model, role=role, research_system=system,
                            environment=environment(role, cfg["duration"], cfg["children"]))
            for child in (True, False):
                self.env = adapters.tools_env(self.cfg, self.root, child)
                calls = self.solve(self.usage, self.end)
                start = next(c["params"] for c in calls if c.get("method") == "thread/start")
                turn = next(c["params"] for c in calls if c.get("method") == "turn/start")
                self.assertEqual((start["baseInstructions"], start["developerInstructions"]), (system, ""))
                self.assertEqual(turn["effort"], "medium")
                self.assertTrue(start["isolatedDynamicTools"])
                self.assertFalse(start["allowProviderModelFallback"])
                self.assertEqual(set(self.report["interface"]["tools"]), set(adapters.tool_names(self.cfg, child)))
        self.thread["instructionSources"] = ["unexpected"]
        with self.assertRaisesRegex(RuntimeError, "configuration mismatch"):
            self.solve(self.usage, self.end)

    def test_dynamic_tools_and_subscription(self):
        call = dict(method="item/tool/call", id=40, params=dict(tool="run_python", arguments=dict(code="pass")))
        with patch("harness.codex.invoke", return_value=dict(success=True)) as invoke:
            sent = self.solve(call, self.usage, self.end)
        invoke.assert_called_once()
        self.assertEqual(sent[-1], dict(id=40, result=dict(success=True)))
        start = next(m["params"] for m in sent if m.get("method") == "thread/start")
        self.assertTrue(start["ephemeral"] and start["isolatedDynamicTools"])
        self.assertFalse(start["allowProviderModelFallback"])
        self.assertEqual(start["environments"], [])
        self.assertEqual({t["name"] for t in start["dynamicTools"]}, {"delegate", "submit", "run_python"})
        self.assertEqual(set(codex.tools(adapters.tools_env(self.cfg, self.root, True))), {"submit", "run_python"})
        self.assertEqual(self.report["auth"], "chatgpt")
        self.assertEqual(self.report["effort"], "high")

    def test_fail_closed_before_start(self):
        for key, bad in (("model", "other"), ("reasoningEffort", "low"), ("isolatedDynamicTools", False),
                         ("instructionSources", ["other"]), ("modelProvider", "other")):
            with self.subTest(key=key), patch.dict(self.thread, {key: bad}), self.assertRaisesRegex(
                    RuntimeError, "configuration mismatch"):
                self.solve(self.usage, self.end)
        self.auth = "apiKey"
        with self.assertRaisesRegex(RuntimeError, "subscription"):
            self.solve(self.usage, self.end)

    def test_tool_and_model_changes_are_rejected(self):
        for event in (dict(method="model/rerouted"), dict(method="item/commandExecution/requestApproval", id=40),
                      dict(method="item/tool/call", id=41, params=dict(tool="shell", arguments={}))):
            with self.subTest(event=event), self.assertRaises(RuntimeError):
                self.solve(event, self.usage, self.end)

    def test_retry_across_startup_and_turn(self):
        retry = dict(method="error", params=dict(willRetry=True))
        self.solve(retry, self.usage, self.end, before_thread=[retry], before_turn=[retry])
        events = self.report["provider_retries"]
        self.assertEqual([x.get("attempt") for x in events], [1, None, 1, 2, None])
        self.assertTrue(events[1]["success"] and events[-1]["success"])

    def test_startup_errors_still_fail_closed(self):
        retry = dict(method="error", params=dict(willRetry=True))
        with self.assertRaisesRegex(RuntimeError, "provider failure"):
            self.solve(before_thread=[dict(method="error", params=dict(willRetry=False))])
        with self.assertRaisesRegex(RuntimeError, "server request"):
            self.solve(before_thread=[dict(method="item/tool/call", id=3)])
        with self.assertRaisesRegex(RuntimeError, "provider failure"):
            self.solve(retry, before_turn=[retry] * self.cfg["provider_retry"]["max_retries"])

    def test_usage_retries_and_completion(self):
        retry = dict(method="error", params=dict(willRetry=True))
        later = dict(self.total, inputTokens=70, totalTokens=80, cachedInputTokens=40)
        update = dict(method=self.usage["method"], params=dict(tokenUsage=dict(total=later)))
        self.solve(retry, self.usage, self.usage, update, self.end)
        self.assertEqual([m["usage"]["totalTokens"] for m in self.report["messages"]], [50, 30])
        self.assertEqual(self.report["messages"][0]["usage"]["input"], 25)
        self.assertTrue(self.report["provider_retries"][-1]["success"])
        with self.assertRaisesRegex(RuntimeError, "counters"):
            codex.usage_delta(self.total, later)
        with self.assertRaisesRegex(RuntimeError, "provider failure"):
            self.solve(*[retry] * (self.cfg["provider_retry"]["max_retries"] + 1))
        with self.assertRaisesRegex(RuntimeError, "disconnected"):
            self.solve(self.usage)

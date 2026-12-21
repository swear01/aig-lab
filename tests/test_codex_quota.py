"""Codex subscription admission tests, without a login or model requests."""

from io import BytesIO
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from harness import codex_quota


class QuotaTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.log = self.root / "codex-quota.jsonl"
        self.cfg = dict(subscription_stop_percent=30, preflight_seconds=2, provider_retry=dict(max_retries=3))
        self.limits = dict(primary=dict(usedPercent=29), secondary=None)
        self.response = dict(ordinaryUsageAllowed=True, rateLimitsByLimitId=dict(codex=self.limits))

    def check(self):
        with patch.object(codex_quota, "_read", return_value=self.response):
            return codex_quota.record(self.root, self.cfg)

    def test_each_window_strictly_below_cap(self):
        self.assertTrue(self.check())
        self.limits["secondary"] = dict(usedPercent=30)
        self.assertFalse(self.check())
        self.limits["secondary"]["usedPercent"] = 29
        self.assertTrue(self.check())
        self.limits["primary"]["usedPercent"] = 31
        self.assertFalse(self.check())
        self.cfg["subscription_stop_percent"] = 32
        self.assertTrue(self.check())
        records = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual([r["allowed"] for r in records], [True, False, True, False, True])
        self.assertTrue(all(r["time"] > 0 for r in records))
        self.assertEqual(self.log.stat().st_mode & 0o777, 0o600)

    def test_unavailable_and_malformed_usage_block_dispatch(self):
        for value in (False, None, 1, "yes"):
            with patch.dict(self.response, ordinaryUsageAllowed=value):
                self.assertFalse(self.check())
        for window in ({}, dict(usedPercent=True), dict(usedPercent=-1), dict(usedPercent=101),
                       dict(usedPercent="0"), dict(usedPercent=1, resetsAt="private")):
            for name in ("primary", "secondary"):
                with patch.dict(self.limits, {name: window}):
                    self.assertFalse(self.check())
        with patch.dict(self.limits, primary=None):
            self.assertFalse(self.check())
        with patch.dict(self.response, rateLimitsByLimitId=dict(other=self.limits), rateLimits=self.limits):
            self.assertFalse(self.check())
        with patch.object(codex_quota, "_read", side_effect=RuntimeError("private")):
            self.assertFalse(codex_quota.record(self.root, self.cfg))
        self.assertNotIn("private", self.log.read_text())

    def test_read_only_cli_and_filtered_evidence(self):
        self.response.update(accountId="private")
        self.limits["primary"].update(windowDurationMins=10080, resetsAt=1800000000, other="private")
        for auth in ("chatgpt", "apiKey"):
            results = [{}, dict(account=dict(type=auth, email="private")), self.response]
            proc = MagicMock(stdin=BytesIO(), stdout=BytesIO(b"".join(
                json.dumps(dict(id=i, result=r)).encode() + b"\n" for i, r in enumerate(results, 1))))
            with patch.dict(os.environ, CODEX_API_KEY="private"), patch("subprocess.Popen") as launch, \
                    patch("os.killpg"):
                launch.return_value.__enter__.return_value = proc
                self.assertEqual(codex_quota.record(self.root, self.cfg), auth == "chatgpt")
            calls = [json.loads(line)["method"] for line in proc.stdin.getvalue().splitlines()]
            expected = ["initialize", "initialized", "account/read"]
            if auth == "chatgpt":
                expected.append("account/rateLimits/read")
            self.assertEqual(calls, expected)
            self.assertNotIn("CODEX_API_KEY", launch.call_args.kwargs["env"])
        self.assertNotIn("private", self.log.read_text())

    def test_blocked_cli_exits_at_deadline(self):
        self.cfg["preflight_seconds"] = 1
        launch = subprocess.Popen
        before = signal.getsignal(signal.SIGALRM)

        def blocked(cmd, **kwargs):
            return launch([sys.executable, "-c", "import signal; signal.alarm(8); signal.pause()"], **kwargs)

        with patch("subprocess.Popen", side_effect=blocked):
            self.assertFalse(codex_quota.record(self.root, self.cfg))
        self.assertEqual(json.loads(self.log.read_text())["error"], "TimeoutError")
        self.assertEqual(signal.getsignal(signal.SIGALRM), before)

"""Exercise the adapter deadline with real pipes, signals and local stand-ins."""

import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from harness import adapters, codex
from harness.common import ROOT, dump, load_config, read


BLOCK = """
import os, signal, sys
signal.alarm(8)
sys.stdin.readline()
fd = os.open(sys.argv[1], os.O_WRONLY)
if sys.argv[2] == "bridge":
    if os.fork():
        signal.pause()
    os.setpgrp()
    signal.alarm(8)
os.write(fd, b"ready")
signal.pause()
"""


class CodexTimeoutTests(unittest.TestCase):
    def check_timeout(self, bridge):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        out = Path(tmp.name) / "run"
        out.mkdir()
        cfg, _ = load_config(ROOT / "configs/batches/e3-astra.json")
        cfg.update(key="astra", model=dict(cfg["models"]["astra"], billing_effective="subscription"))
        dump(out / "config.json", cfg)
        fifo = out / "live"
        os.mkfifo(fifo)
        fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, fd)
        processes = []
        launch = subprocess.Popen

        def fake_client(cmd, **kwargs):
            role = "cli" if cmd[0] == "codex" else "bridge"
            proc = launch([sys.executable, "-c", BLOCK, str(fifo), role], **kwargs)
            processes.append(proc)
            return proc

        def call_bridge(proc, cfg, prompt, report, state, env, cleanup):
            codex.invoke(dict(tool="run_python", arguments=dict(code="pass")), codex.tools(env), env, cleanup)

        if bridge:
            self.enterContext(patch("harness.codex.solve", call_bridge))
        with patch("harness.codex.subprocess.Popen", fake_client):
            result = adapters.harness(out, "fixture", time.monotonic() + 0.5)
        self.assertTrue(result["timeout"])
        self.assertEqual(read(out / "root/metrics.json"), result)
        self.assertFalse((out / "infra_error").exists())
        self.assertEqual([p.returncode for p in processes], [-signal.SIGKILL] * (2 if bridge else 1))
        self.assertEqual(os.read(fd, 5), b"ready")
        # EOF also proves the bridge helper in its own process group exited.
        self.assertTrue(select.select([fd], [], [], 2)[0])
        self.assertEqual(os.read(fd, 1), b"")

    def test_deadline_interrupts_blocked_codex_stdout(self):
        self.check_timeout(bridge=False)

    def test_deadline_reaps_root_bridge_and_helper(self):
        self.check_timeout(bridge=True)

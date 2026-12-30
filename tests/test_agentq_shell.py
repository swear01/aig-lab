import subprocess
import unittest
from unittest.mock import Mock

from agentq.mcp import shell


class Shell(unittest.TestCase):
    def test_brace_expansion(self):
        client = Mock()
        client.call.return_value = {"id": 1, "state": "queued"}
        shell(client, "task", {"command": "echo d{12,13}.aig", "background": True}, 1)
        argv = client.call.call_args.kwargs["argv"]
        self.assertEqual(argv[:2], ["bash", "-c"])
        self.assertEqual(subprocess.check_output(argv, text=True), "d12.aig d13.aig\n")

from contextlib import ExitStack
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

from harness import flash_pool, slots


class FlashPoolTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.stack.enter_context(patch.object(slots, "LOCK_ROOT", self.root / "locks"))
        self.profile = dict(cpus=4, gpus=[])

    def pool(self, *cpusets, name="batch"):
        return flash_pool.pool(self.root / name, dict(cpusets=list(cpusets)), self.profile)

    def connect(self, path):
        client = self.stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET))
        client.settimeout(5)
        client.connect(path)
        return client

    def test_fifo_and_cancellation(self):
        with self.pool("0-3") as path:
            holder = self.connect(path)
            self.assertEqual(holder.recv(64), b"0-3")
            first = self.connect(path)
            self.connect(path).close()
            last = self.connect(path)
            holder.close()
            self.assertEqual(first.recv(64), b"0-3")
            last.setblocking(False)
            with self.assertRaises(BlockingIOError):
                last.recv(64)
            last.settimeout(5)
            first.close()
            self.assertEqual(last.recv(64), b"0-3")

    def test_disjoint_leases_and_host_exclusion(self):
        with self.pool("0-3", "4-7") as path:
            first, second = self.connect(path), self.connect(path)
            self.assertEqual(first.recv(64), b"0-3")
            self.assertEqual(second.recv(64), b"4-7")
            with self.assertRaisesRegex(RuntimeError, "still running"), self.pool("8-11", name="other"):
                self.fail("concurrent host queue")
            with self.assertRaisesRegex(RuntimeError, "reserved"), slots.reserve(self.profile, "4-7"):
                self.fail("ordinary batch reused pool cores")
            third = self.connect(path)
            second.close()
            self.assertEqual(third.recv(64), b"4-7")
        self.assertFalse(Path(path).exists())
        self.assertEqual(first.recv(64), b"")
        with slots.reserve(self.profile, "0-3"):
            pass

    def test_partial_reservation_rollback(self):
        with slots.reserve(self.profile, "4-7"):
            with self.assertRaisesRegex(RuntimeError, "reserved"), self.pool("0-3", "4-7"):
                self.fail("accepted overlap")
            with self.pool("0-3"):
                pass

    def test_unexpected_waiter_data_does_not_break_the_pool(self):
        with self.pool("0-3") as path:
            holder = self.connect(path)
            self.assertEqual(holder.recv(64), b"0-3")
            malformed = self.connect(path)
            waiting = self.connect(path)
            malformed.sendall(b"x")
            self.assertEqual(malformed.recv(64), b"")
            holder.close()
            self.assertEqual(waiting.recv(64), b"0-3")

    def test_bad_active_client_disconnects_all_and_propagates(self):
        with self.assertRaisesRegex(RuntimeError, "unexpected data"):
            with self.pool("0-3") as path:
                holder = self.connect(path)
                self.assertEqual(holder.recv(64), b"0-3")
                waiting = self.connect(path)
                holder.sendall(b"x")
                self.assertEqual(holder.recv(64), b"")
                self.assertEqual(waiting.recv(64), b"")
        with self.pool("0-3"):
            pass


if __name__ == "__main__":
    unittest.main()

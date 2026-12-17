"""Offline checks for verified fleet archive collection."""

import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from harness import collect


class CollectTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.batch = "run-01"
        self.src = self.base / "remote" / self.batch
        (self.src / "task").mkdir(parents=True)
        (self.src / "call").mkdir()
        (self.src / "call/task").symlink_to("../task")
        (self.src / "workspace.tar.gz").write_bytes(b"opaque bytes")
        self.write("batch.json", dict(id=self.batch, host="worker"))
        self.write("progress.json", dict(pending=0, active=[], halted=False, done={"example": "auto"}))
        self.write("summary.json", dict(planned=1))
        self.local = self.base / "local"
        self.target = self.local / self.batch / "hosts/worker"
        self.records = [dict(host=h, root=str(self.local / "<batch>")) for h in ("central", "worker")]
        for obj, key, value in [(collect, "BASE", self.local), (collect.socket, "gethostname", lambda: "central")]:
            fix = patch.object(obj, key, value)
            fix.start()
            self.addCleanup(fix.stop)

    def write(self, name, data):
        (self.src / name).write_text(json.dumps(data))

    def copy(self, cmd, check):
        self.assertTrue(check)
        self.assertEqual(cmd[0], "rsync")
        self.assertEqual(cmd[-2], f"worker:{self.local / self.batch}/")
        shutil.copytree(self.src, cmd[-1], symlinks=True)

    def test_copy_then_explicit_removal_request(self):
        entries = collect.inventory(self.src)
        digest = collect.checksum(entries)
        with patch.object(collect.subprocess, "run", side_effect=self.copy) as copy, \
                patch.object(collect, "request", side_effect=[entries, entries, digest]) as request:
            self.assertEqual(collect.collect(self.records, "worker", self.batch, False), digest)
            request.assert_called_once_with("worker", self.batch)
            self.assertEqual(collect.inventory(self.target), entries)
            manifest = json.loads((self.target.parent / "worker.manifest.json").read_bytes())
            self.assertEqual(manifest["entries"], entries)
            self.assertEqual(collect.collect(self.records, "worker", self.batch, True), digest)
            request.assert_called_with("worker", self.batch, digest)
            copy.assert_called_once()

    def test_mismatch_never_requests_removal(self):
        entries = collect.inventory(self.src)
        (self.src / "workspace.tar.gz").write_bytes(b"changed")
        with patch.object(collect.subprocess, "run", side_effect=self.copy), \
                patch.object(collect, "request", return_value=entries) as request, \
                self.assertRaisesRegex(ValueError, "mismatch"):
            collect.collect(self.records, "worker", self.batch, True)
        request.assert_called_once_with("worker", self.batch)
        self.assertFalse(self.target.exists())

    def test_remote_rechecks_before_removal(self):
        with patch.object(collect, "BASE", self.src.parent), \
                patch.object(collect.socket, "gethostname", return_value="worker"):
            original = collect.remote("worker", self.batch)
            (self.src / "extra").mkdir()
            with self.assertRaisesRegex(ValueError, "changed"):
                collect.remote("worker", self.batch, collect.checksum(original))
            self.assertTrue((self.src / "task").is_dir())
            self.write("progress.json", dict(pending=1, active=[], halted=False))
            with self.assertRaisesRegex(ValueError, "active"):
                collect.remote("worker", self.batch)

    def test_rejects_untrusted_paths(self):
        with patch.object(collect, "request") as request:
            for host, batch in [("worker", ".."), ("worker", "/outside"), ("central", self.batch),
                                ("unknown", self.batch), ("-worker", self.batch)]:
                with self.subTest(host=host, batch=batch), self.assertRaises(ValueError):
                    collect.collect(self.records, host, batch, True)
            request.assert_not_called()
        (self.src / "escape").symlink_to("../..")
        with self.assertRaisesRegex(ValueError, "link"):
            collect.inventory(self.src)

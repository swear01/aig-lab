"""Run the isolated transfer script on disposable files without model credentials."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from harness import research_snapshot as snap


class ResearchSnapshot(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "source"
        self.store = self.root / "snapshots"
        self.policy = {"max_files": 8, "max_bytes": 1024}
        self.base = "sha256:" + "a" * 64
        skill = self.source / "skills" / "sample"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("Sample document.")
        self.document = self.source / "AGENTS.md"
        self.document.write_text("Local test document.")
        (self.root / "AGENTS.md").write_text("Host-only test document.")
        self.initial = self.freeze()
        # Replace the Docker transport only. Run the same python3 -I -S process for each call.
        launch = self.root / "exec.py"
        launch.write_text('''import os, sys
from pathlib import Path
assert sys.argv[1:3] == ["exec", "-i"]
work = Path(sys.argv[3])
os.environ["HOME"] = str(work)
cmd = sys.argv[4:]
cmd[5] = cmd[5].replace('Path("/work")', f'Path({str(work)!r})')
os.execv(sys.executable, cmd)
''')
        self.docker = [sys.executable, "-I", "-B", str(launch)]
        self.deadline = time.monotonic() + 30

    def freeze(self):
        return snap.freeze(self.source, self.store, self.base, self.policy)

    def workspace(self, name, dev=None):
        work = self.root / name
        work.mkdir()
        snap.probe(self.docker, str(work), self.deadline, self.store, self.initial, self.base, self.policy, dev)
        return work

    def test_joint_identity_and_tamper(self):
        self.assertEqual(self.initial, self.freeze())
        self.assertNotEqual(self.initial, snap.freeze(self.source, self.store, "b" * 64, self.policy))
        self.document.write_text("Changed documentation.")
        self.assertNotEqual(self.initial, self.freeze())
        self.document.write_text("Local test document.")
        self.assertEqual(self.initial, self.freeze())
        self.document.chmod(self.document.stat().st_mode ^ 0o100)
        self.assertNotEqual(self.initial, self.freeze())
        current = self.store / self.initial
        (current / "files" / "AGENTS.md").write_text("other")
        with self.assertRaises(ValueError):
            snap.verify(self.store, self.initial, self.base, self.policy)
        with self.assertRaises(ValueError):
            snap.verify(self.store, "../outside", self.base, self.policy)

    def test_permissions_and_manifest_are_checked(self):
        current = self.store / self.initial
        entry = current / "files" / "AGENTS.md"
        original = entry.stat().st_mode
        entry.chmod(original ^ 0o100)
        with self.assertRaises(ValueError):
            self.freeze()
        entry.chmod(original)
        (current / "manifest.json").write_text("{}")
        with self.assertRaises(ValueError):
            self.freeze()

    def test_admission(self):
        for path, text in [("run.json", "{}"), (".env", "x"), ("injected\nfile", "-"),
                           ("lookup.py", "ex9999_map"), ("index", "b" * 64), ("sub", "api_key='fixture'"),
                           ("old.aag", "a"), ("empty", "\0"), ("answer", "aag 2 2 0 0 0"),
                           ("big", "x" * self.policy["max_bytes"])]:
            with self.subTest(path=path):
                item = self.source / path
                item.write_text(text)
                with self.assertRaises(ValueError):
                    self.freeze()
                item.unlink()
        with self.assertRaises(ValueError):
            snap.freeze(self.source, self.store, self.base, dict(self.policy, max_files=1))

    def test_links_and_devices(self):
        item = self.source / "pointer"
        for method in (lambda: item.symlink_to(self.root), lambda: item.symlink_to(self.document),
                       lambda: item.hardlink_to(self.document), lambda: os.mkfifo(item)):
            method()
            with self.assertRaises(ValueError):
                self.freeze()
            item.unlink()

    def test_discovery_reset_and_capture(self):
        dev = self.root / "dev"
        dev.mkdir()
        (dev / "test").write_text("approved")
        with self.assertRaises(ValueError):
            snap.stage(self.docker, "", self.deadline, self.store, self.initial, self.base, self.policy, dev,
                       development_sha256="f" * 64)
        work = self.workspace("outer", dev)
        index = (work / "INDEX.txt").read_text().splitlines()
        self.assertIn(str(work / "environment" / "skills" / "sample" / "SKILL.md"), index)
        self.assertIn(str(work / "development" / "test"), index)
        candidate = self.root / "candidate"
        self.assertEqual(snap.capture(self.docker, str(work), self.deadline, candidate, self.policy),
                         snap.content_hash(self.source, self.policy))
        self.assertEqual(self.initial, snap.freeze(candidate, self.store, self.base, self.policy))
        self.assertFalse((candidate / "test").exists())
        (work / "environment" / "AGENTS.md").write_text("new version")
        snap.capture(self.docker, str(work), self.deadline, self.root / "change", self.policy)
        self.assertNotEqual(self.initial, snap.freeze(self.root / "change", self.store, self.base, self.policy))
        fresh = self.workspace("inner")
        self.assertEqual((fresh / "environment" / "AGENTS.md").read_bytes(), self.document.read_bytes())
        self.assertFalse((fresh / "development").exists())
        with self.assertRaises(subprocess.CalledProcessError):
            snap.probe(self.docker, str(fresh), self.deadline, self.store, self.initial, self.base, self.policy)
        (fresh / "environment" / "bad").symlink_to(self.document)
        with self.assertRaises(ValueError):
            snap.capture(self.docker, str(fresh), self.deadline, self.root / "unsafe", self.policy)

    def test_empty_environment(self):
        source = self.root / "empty"
        source.mkdir()
        self.initial = snap.freeze(source, self.store, self.base, self.policy)
        work = self.workspace("blank")
        self.assertEqual((work / "INDEX.txt").read_bytes(), b"")

    def test_capture_rejects_untrusted_names(self):
        for name in ("../outside", "/abs", "folder/../outside", "bad\nname", "./file", ""):
            with patch.object(snap, "_exec", return_value=json.dumps([[name, 0o644, ""]])):
                with self.assertRaises(ValueError):
                    snap.capture(self.docker, "", self.deadline, self.root / "destination", self.policy)
            self.assertFalse((self.root / "outside").exists())
            self.assertFalse((self.root / "destination").exists())

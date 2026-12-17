"""Offline checks for both Docker image stores."""

import hashlib
import io
import json
import subprocess
import tarfile
import unittest
from unittest.mock import patch

from harness import identity


class IdentityTests(unittest.TestCase):
    def setUp(self):
        self.layers = ["sha256:" + digit * 64 for digit in "12"]
        self.config = json.dumps({"rootfs": {"diff_ids": self.layers}}).encode()
        self.digest = "sha256:" + hashlib.sha256(self.config).hexdigest()
        self.manifest = "sha256:" + "3" * 64
        self.definition = dict(config_digest=self.digest, layers=self.layers,
                               daemon_ids=[self.manifest, self.digest])

    def inspect(self, daemon_id):
        record = dict(Id=daemon_id, Config={}, RootFS={"Layers": self.layers})
        return subprocess.CompletedProcess([], 0, stdout=json.dumps([record]).encode())

    def stream(self, config):
        stream = io.BytesIO()
        path = "blobs/" + self.digest.replace(":", "/")
        manifest = json.dumps([{"Config": path}]).encode()
        with tarfile.open(fileobj=stream, mode="w") as archive:
            for name, content in [(path, config), ("manifest.json", manifest)]:
                info = tarfile.TarInfo(name)
                info.size = len(content)
                archive.addfile(info, io.BytesIO(content))
        stream.seek(0)
        return stream

    @patch("harness.identity.subprocess.run")
    def test_classic_store(self, run):
        run.side_effect = [subprocess.CompletedProcess([], 1, stderr=b"No such image"),
                           self.inspect(self.digest)]
        result = identity.verify_image(["docker"], self.definition)
        self.assertEqual(result["daemon_id"], self.digest)
        self.assertEqual([call.args[0][-1] for call in run.call_args_list], self.definition["daemon_ids"])

    @patch("harness.identity.subprocess.run")
    @patch("harness.identity.subprocess.Popen")
    def test_stream_config_hash(self, popen, run):
        run.return_value = self.inspect(self.manifest)
        proc = popen.return_value.__enter__.return_value
        proc.stdout = self.stream(self.config)
        proc.wait.return_value = 0
        result = identity.verify_image(["docker"], self.definition)
        self.assertEqual(result, dict(config_digest=self.digest, daemon_id=self.manifest, layers=self.layers))
        proc.stdout = self.stream(self.config + b" ")
        with self.assertRaisesRegex(ValueError, "config digest mismatch"):
            identity.verify_image(["docker"], self.definition)

    @patch("harness.identity.subprocess.run")
    def test_wrong_layers_or_daemon_id(self, run):
        run.return_value = self.inspect(self.digest)
        with self.assertRaisesRegex(ValueError, "unexpected local image ID"):
            identity.verify_image(["docker"], self.definition)
        run.return_value = self.inspect(self.manifest)
        definition = dict(self.definition, layers=self.layers[::-1])
        with self.assertRaisesRegex(ValueError, "RootFS"):
            identity.verify_image(["docker"], definition)

    @patch("harness.identity.subprocess.run")
    def test_unpinned_image(self, run):
        with self.assertRaisesRegex(ValueError, "full sha256"):
            identity.verify_image(["docker"], dict(self.definition, daemon_ids=["local:latest"]))
        run.assert_not_called()
        run.return_value = subprocess.CompletedProcess([], 1, stderr=b"No such image")
        with self.assertRaisesRegex(ValueError, "none of the pinned"):
            identity.verify_image(["docker"], self.definition)

    def test_discover_config_without_build_metadata(self):
        self.assertEqual(identity._check_archive(self.stream(self.config), None, self.layers), self.digest)
        with self.assertRaisesRegex(ValueError, "RootFS layers disagree"):
            identity._check_archive(self.stream(self.config), None, self.layers[::-1])

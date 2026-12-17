"""Offline tests for the source build command and its evidence."""

import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from harness.images import build


class ImageTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.out = self.base / "output"
        self.endpoint = "unix:///example.sock"

    def test_build_and_identity(self):
        for use_config in (False, True):
            with self.subTest(classic=use_config):
                self.check_store(use_config, True)

    def test_index_only_metadata(self):
        self.check_store(False, False)

    def check_store(self, use_config, provides_config):
        out = self.base / str(use_config)
        config = "sha256:" + "a" * 64
        manifest = "sha256:" + "b" * 64
        layer = "sha256:" + "c" * 64
        local = config if use_config else manifest

        prefix = ["docker", "--config", str(out / ".docker"), "--host", self.endpoint]

        def docker(args, **kwargs):
            self.assertEqual(args[:len(prefix)], prefix)
            command = args[len(prefix):]
            if command[0] == "build":
                self.assertTrue(kwargs["check"])
                self.assertEqual(args[-1], str(build.HERE))
                self.assertIn("JOBS=3", args)
                path = Path(args[args.index("--metadata-file") + 1])
                metadata = {"containerimage.digest": manifest}
                if provides_config:
                    metadata["containerimage.config.digest"] = config
                path.write_text(json.dumps(metadata))
                return
            self.assertIn(command, (["image", "inspect", manifest], ["image", "inspect", config]))
            image = {"Id": local, "RootFS": {"Layers": [layer]}}
            return subprocess.CompletedProcess(args, int(args[-1] != local), json.dumps([image]))

        with patch.object(build.run, "docker_endpoint", return_value=self.endpoint), \
                patch.object(build.subprocess, "run", side_effect=docker), patch("builtins.print"), \
                patch.object(build, "Path", return_value=self.base):
            with patch.object(build, "config_digest", return_value=config) as discover:
                build.build(out, 3)
                if provides_config:
                    discover.assert_not_called()
                else:
                    discover.assert_called_once_with(prefix, local, [layer])
        record = build.read(out / "manifest.json")
        self.assertEqual(record["id"], local)
        self.assertEqual(record["image"], dict(config_digest=config, layers=[layer],
                                               daemon_ids=[manifest, config]))
        for name, digest in record["source"].items():
            self.assertEqual(hashlib.sha256((build.HERE / name).read_bytes()).hexdigest(), digest)

    def test_failed_build_does_not_publish_manifest(self):
        with patch.object(build.run, "docker_endpoint", return_value=self.endpoint), \
                patch.object(build.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "docker")), \
                patch.object(build, "Path", return_value=self.base), self.assertRaises(subprocess.CalledProcessError):
            build.build(self.out, 2)
        self.assertTrue((self.out / "run.json").is_file())
        self.assertFalse((self.out / "manifest.json").exists())

    def test_unsafe_output_or_jobs_rejected(self):
        with self.assertRaises(ValueError):
            build.build(Path("/"), 1)
        with self.assertRaises(ValueError):
            build.build(self.out, 0)

"""Offline checks for image staging. No Docker, CUDA or native tools required."""

import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from bench import run
from harness.images import build, make_cpu, make_gpu


class ImageTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.layer = self.root / "layer"
        self.layer.mkdir()

    def test_cpu_stages_only_reviewed_files(self):
        args = SimpleNamespace(base="cpu-test", manifest=self.root / "manifest.json",
                               payload=self.root / "payload")
        manifest = dict(base=args.base, abc="abc-test", python="python-test",
                        yosys="yosys-test", sha256={})
        for name in ("usr/local/bin/abc", "usr/local/bin/yosys", "usr/local/bin/yosys-core",
                     "opt/eda/README.txt", "opt/eda/lib/ld-linux-x86-64.so.2"):
            path = args.payload / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(name.encode())
            manifest["sha256"][name] = run.digest(path.read_bytes())
        (args.payload / "previous-run").touch()
        args.manifest.write_text(json.dumps(manifest))
        make_cpu.stage(args, self.layer)
        self.assertEqual(build.inventory(self.layer), manifest["sha256"])
        (args.payload / "usr/local/bin/abc").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "hash mismatch"):
            make_cpu.stage(args, self.layer)

    def test_gpu_strips_paths_without_shifting_bytes(self):
        src = self.root / "optimizer"
        lib = self.root / "libcudart.so"
        src.write_bytes(b"/home/build/src/file.cc\0/lib/toolset\0end")
        lib.write_bytes(b"runtime")
        args = SimpleNamespace(aig=src, lib=[lib], cadical_dir="/home/build/src/",
                               rpath="/lib/toolset")
        with patch.object(subprocess, "run") as strip:
            make_gpu.stage(args, self.layer)
        strip.assert_called_once()
        binary = (self.layer / "opt/aig/aig").read_bytes()
        self.assertIn(b"/opt/aig\0", binary)
        self.assertEqual(len(binary), src.stat().st_size)
        self.assertIn("usr/local/bin/aig", build.inventory(self.layer))
        (self.layer / "opt/aig/aig").write_bytes(src.read_bytes())
        with self.assertRaisesRegex(ValueError, "private build path"):
            build.inventory(self.layer)

    def test_copy_failure_cleans_stopped_container(self):
        base = "sha256:" + "0" * 64
        with patch.object(run, "image_id", return_value=base), \
                patch.object(subprocess, "check_output", return_value="fixture") as create, \
                patch.object(subprocess, "run", side_effect=[OSError, None]) as command:
            with self.assertRaises(OSError):
                build.install(["docker"], base, self.layer)
        self.assertIn("--pull=never", create.call_args.args[0])
        self.assertEqual(command.call_args.args[0], ["docker", "rm", "fixture"])

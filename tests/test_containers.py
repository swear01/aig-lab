import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from bench import resources
from harness import containers, relay_batch, slots
from harness.common import ROOT

PROFILE = json.loads((ROOT / "configs/resources/e0-cpu.json").read_bytes())
CPUSET = "4-5,28-29"
MEMORY = PROFILE["memory_mib"] * 1024**2
FILES = {
    "cpu/cpu.cfs_quota_us": "400000", "cpu/cpu.cfs_period_us": "100000",
    "cpuset/cpuset.effective_cpus": CPUSET, "cpuacct/cpuacct.usage": "61500000999",
    "memory/memory.limit_in_bytes": str(MEMORY), "memory/memory.memsw.limit_in_bytes": str(MEMORY),
    "memory/memory.max_usage_in_bytes": "104857600", "memory/memory.failcnt": "0",
    "memory/memory.memsw.failcnt": "0",
    "memory/memory.oom_control": "oom_kill_disable 0\nunder_oom 0\noom_kill 0",
    "pids/pids.max": str(PROFILE["pids"]), "pids/pids.peak": "17", "pids/pids.events": "max 0",
}


class CgroupV1Test(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        for name, text in FILES.items():
            self.write(name, text)
        for item in (patch.object(containers, "CGROUP", self.root),
                     patch.dict(os.environ, {containers.GUEST_ENV: "v1"}),
                     patch.object(containers.os, "sched_getaffinity", return_value={4, 5, 28, 29}),
                     patch.object(containers.os, "times", return_value=(1.0, 0.5, 50.0, 9.0, 0.0))):
            item.start()
            self.addCleanup(item.stop)

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(text + "\n")

    def check(self):
        values = json.loads(json.dumps(containers.read()))
        containers.validate(values, "v1", PROFILE, CPUSET)
        return values

    def test_values(self):
        values = self.check()
        self.assertEqual(containers.cpu(), 61.500000999)
        self.assertEqual((values["usage_usec"], values["process_seconds"]), (61500000, 60.5))
        self.assertEqual((values["memory.peak"], values["pids.peak"]), (104857600, 17))
        self.assertEqual(values["memory.events"], {"oom": 0, "oom_kill": 0, "max": 0})

    def test_every_file_is_required(self):
        for name, text in FILES.items():
            with self.subTest(name):
                (self.root / name).unlink()
                with self.assertRaises(FileNotFoundError):
                    containers.read()
                self.write(name, text)
        self.write("memory/memory.oom_control", "oom_kill_disable 0\nunder_oom 0")
        with self.assertRaises(KeyError):
            containers.read()

    def test_wrong_limits_are_rejected(self):
        for name, text in {"cpu/cpu.cfs_quota_us": "-1", "cpuset/cpuset.effective_cpus": "0-47",
                           "memory/memory.limit_in_bytes": "9223372036854771712",
                           "memory/memory.memsw.limit_in_bytes": str(MEMORY + 4096),
                           "memory/memory.max_usage_in_bytes": "0", "pids/pids.max": "max",
                           "pids/pids.events": "max 1", "cpuacct/cpuacct.usage": "59000000000"}.items():
            with self.subTest(name):
                self.write(name, text)
                with self.assertRaises(ValueError):
                    self.check()
                self.write(name, FILES[name])

    def test_memory_events(self):
        self.write("memory/memory.failcnt", "3")
        self.write("memory/memory.memsw.failcnt", "4")
        self.write("memory/memory.max_usage_in_bytes", str(MEMORY + 4096))
        self.write("memory/memory.oom_control", "oom_kill_disable 0\nunder_oom 1\noom_kill 2")
        self.assertEqual(self.check()["memory.events"], {"oom": 2, "oom_kill": 2, "max": 7})
        self.write("memory/memory.oom_control", "oom_kill_disable 1\nunder_oom 0\noom_kill 0")
        with self.assertRaises(RuntimeError):
            containers.read()

    def test_version_must_be_named(self):
        with patch.dict(os.environ), self.assertRaises(KeyError):
            del os.environ[containers.GUEST_ENV]
            containers.cpu()
        with patch.dict(os.environ, {containers.GUEST_ENV: "auto"}), self.assertRaises(ValueError):
            containers.read()


class ContainerTest(unittest.TestCase):
    def test_v2_uses_the_existing_probe(self):
        with patch.dict(os.environ, {containers.GUEST_ENV: "v2"}), \
                patch.object(containers.baseline_guest, "cpu", return_value=3.5), \
                patch.object(containers.subprocess, "check_output", return_value=b'{"a": 1}') as output:
            self.assertEqual((containers.cpu(), containers.read()), (3.5, {"a": 1}))
        self.assertEqual(output.call_args.args[0], [sys.executable, "-I", "-B", "-S", "-c", slots.PROBE])

    def test_image_id(self):
        for text in ("a" * 64, "sha256:" + "a" * 64):
            with patch.object(containers.subprocess, "check_output", return_value=text + "\n") as output:
                self.assertEqual(containers.image_id(["podman", "--root", "x"], "name"), "sha256:" + "a" * 64)
            self.assertEqual(output.call_args.args[0][:5], ["podman", "--root", "x", "image", "inspect"])

    def test_command(self):
        self.assertEqual(containers.command("podman --root '/a b'"), ["podman", "--root", "/a b"])
        with self.assertRaises(ValueError):
            containers.command(" ")

    def test_start_gate(self):
        now = [100.0]
        with patch.object(containers.time, "monotonic", side_effect=lambda: now[0]), \
                patch.object(containers.time, "sleep", side_effect=lambda s: now.__setitem__(0, now[0] + s)):
            gate = containers.StartGate(5)
            starts = []
            for _ in range(3):
                gate.wait()
                starts.append(now[0])
        self.assertEqual(starts, [100, 105, 110])

    def test_whole_cores(self):
        with patch.object(slots, "_siblings", side_effect=lambda cpu: {cpu % 24, cpu % 24 + 24}):
            slots.check_whole_cores(PROFILE, [CPUSET, "6-7,30-31"])
            for cpuset in ("4-7", "4-5,29-30"):
                with self.subTest(cpuset), self.assertRaises(ValueError):
                    slots.check_whole_cores(PROFILE, [cpuset])

    def test_job_command(self):
        """The named client and version reach the container; the rest matches the Docker command."""
        calls = []

        def run(cmd):
            calls.append(cmd)
            raise RuntimeError("stop")

        with tempfile.TemporaryDirectory() as tmp, patch.object(slots, "LOCK_ROOT", Path(tmp) / "locks"), \
                patch.object(relay_batch.subprocess, "check_output", side_effect=run):
            for i, (client, version) in enumerate(((["docker"], "v2"), (["podman", "--root", "x"], "v1"))):
                out = Path(tmp) / str(i)
                (out / "case").mkdir(parents=True)
                with self.assertRaisesRegex(RuntimeError, "stop"):
                    relay_batch.job({}, out, "image", PROFILE, CPUSET, ("case", {"depth": 9}, 1, "joint"),
                                    client, version, containers.StartGate(0))
                self.assertEqual(calls[i][:len(client) + 1], [*client, "run"])
                self.assertIn(f"{containers.GUEST_ENV}={version}", calls[i])
                self.assertIn(resources.docker_args(PROFILE, CPUSET)[0], calls[i])


if __name__ == "__main__":
    unittest.main()

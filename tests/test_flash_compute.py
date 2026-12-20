"""Exercise live quota changes and jobs on test CPUs, without a model or GPU."""

from contextlib import ExitStack
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from bench import resources, run
from harness import batch, driver, flash_compute, flash_pool, slots
from harness.common import ROOT, fingerprint, load_config, read


class ComputeTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.stack.enter_context(patch.object(slots, "LOCK_ROOT", self.root / "locks"))
        self.cfg, self.profile = load_config(ROOT / "configs/batches/e3-flash-pilot.json")
        self.cfg["cpusets"] = self.cfg["machines"][0]["cpusets"]

    def test_dispatch_limits_agents_before_starting_workers(self):
        config = ROOT / "configs/batches/e3-flash-pilot.json"
        self.cfg["source"] = fingerprint(config, self.cfg)
        with patch("harness.flash_capacity.available_mib", return_value=48 * 1024), \
                patch.object(batch, "schedule") as schedule:
            batch.dispatch(self.root, self.cfg, self.root)
        self.assertEqual(read(self.root / "admission.json")["agents"], 2)
        self.assertEqual(schedule.call_args.args[-2], [self.cfg["scheduling"]["idle_cpuset"]] * 2)

    def test_idle_update_failure_returns_slot_and_propagates(self):
        with flash_pool.pool(self.root, self.cfg, self.profile) as pool, ExitStack() as stack:
            compute = flash_compute.Compute(self.cfg, {}, pool, [], self.profile)
            stack.callback(compute.finish)
            compute.group, compute.init = self.root, os.getpid()
            (self.root / "cgroup.procs").write_text(str(compute.init))
            stop, _ = map(stack.enter_context, socket.socketpair())
            call, _peer = map(stack.enter_context, socket.socketpair())
            with patch.object(compute, "move", side_effect=[None, RuntimeError("idle update failed")]):
                self.assertTrue(compute.acquire(stop, call))
                with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as waiter:
                    waiter.settimeout(5)
                    waiter.connect(pool)
                    with self.assertRaisesRegex(RuntimeError, "idle update failed"):
                        compute.serve(None, stop)
                    self.assertIsNone(compute.lease)
                    self.assertEqual(waiter.recv(64).decode(), self.cfg["cpusets"][0])

    def test_wait_cancelled_at_deadline(self):
        report = {}
        with flash_pool.pool(self.root, self.cfg, self.profile) as pool, ExitStack() as stack:
            stop, wake = map(stack.enter_context, socket.socketpair())
            wake.close()
            with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as holder:
                holder.connect(pool)
                holder.recv(64)
                compute = flash_compute.Compute(self.cfg, report, pool, [], self.profile)
                call, _ = map(stack.enter_context, socket.socketpair())
                self.assertFalse(compute.acquire(stop, call))
                compute.finish()
        self.assertIsNone(report["compute_leases"][0]["granted"])
        self.assertEqual(report["compute_seconds"], 0)
        self.assertGreater(report["queue_wait_seconds"], 0)

    @unittest.skipUnless(shutil.which("docker"), "requires Docker and the E3 image")
    def test_live_job_holds_slot_and_releases_on_exit(self):
        docker = ["docker", "--config", str(self.root / "docker"), "--host", run.docker_endpoint()]
        for image in self.cfg["image"]["daemon_ids"]:
            if not subprocess.run([*docker, "image", "inspect", image], capture_output=True).returncode:
                break
        else:
            self.skipTest("E3 image not installed")
        cores = sorted(os.sched_getaffinity(0) & set(range(16)))[:self.profile["cpus"]]
        if len(cores) < self.profile["cpus"]:
            self.skipTest("insufficient test cores")
        idle, cpuset = str(cores[0]), ",".join(map(str, cores))
        self.cfg["cpusets"] = [cpuset]
        self.cfg["scheduling"]["idle_cpuset"] = idle
        profile = dict(read(ROOT / "configs/resources/smoke.json"), cpus=len(cores))
        report = {}
        deadline = time.monotonic() + self.cfg["preflight_seconds"]
        with ExitStack() as stack:
            pool = stack.enter_context(flash_pool.pool(self.root, self.cfg, profile))
            compute = flash_compute.Compute(self.cfg, report, pool, docker, profile)
            stack.callback(compute.finish)
            limits = resources.docker_args(compute.idle_profile, idle)
            name = stack.enter_context(run.container(docker, image, deadline, driver.IDLE, limits))
            run.checked([*docker, "start", name], run.remaining(deadline))
            slots.measure(docker, name, deadline, compute.idle_profile, idle)
            with compute.serving(name, self.root, deadline) as endpoint:
                cfg = dict(compute_socket=endpoint, deadline=deadline)
                with flash_compute.tool(cfg):
                    slots.measure(docker, name, deadline, profile, cpuset)
                    run.checked([*docker, "exec", name, "python3", "-c",
                                 "from aigblocks.search import start; import os; os.mkfifo('gate'); "
                                 "start(['cat', 'gate'], 'worker')"], run.remaining(deadline))
                with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as waiter:
                    waiter.connect(pool)
                    with flash_compute.tool(cfg):
                        self.assertTrue(report["compute_leases"][0]["background"])
                        run.checked([*docker, "exec", name, "sh", "-c", "echo ok > gate"], run.remaining(deadline))
                    waiter.settimeout(run.remaining(deadline))
                    self.assertEqual(waiter.recv(64).decode(), cpuset)
                    slots.measure(docker, name, deadline, compute.idle_profile, idle)
        self.assertEqual(len(report["compute_leases"]), 1)
        self.assertGreater(report["compute_seconds"], 0)
        self.assertEqual(report["final_cpuset"], idle)

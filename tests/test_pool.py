import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from harness import containers, pool, relay_batch, slots
from harness.common import ROOT

PROFILE = json.loads((ROOT / "configs/resources/relay-4g.json").read_bytes())
POOL = ROOT / "configs/pools/smt24-shared.json"


class PoolTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        for item in (patch.object(slots, "LOCK_ROOT", self.root / "locks"),
                     patch.object(slots, "online", return_value=set(range(48))),
                     patch.object(slots, "_siblings", side_effect=lambda cpu: {cpu % 24, cpu % 24 + 24})):
            item.start()
            self.addCleanup(item.stop)
        self.pool = pool.load(POOL, PROFILE)

    def load(self, **changes):
        path = self.root / "pool.json"
        path.write_text(json.dumps({**self.pool, **changes}))
        return pool.load(path, PROFILE)

    def test_rejected_settings(self):
        for changes in (dict(forbidden="23"), dict(cpus="4-5"), dict(jobs=17), dict(jobs=0), dict(jobs=True),
                        dict(memory_mib=None), dict(cpus="4-3"), dict(forbidden=None), dict(extra=1)):
            with self.subTest(changes), self.assertRaises(ValueError):
                self.load(**changes)
        self.assertEqual(self.load(forbidden="")["forbidden"], "")

    def test_host(self):
        meminfo = self.root / "meminfo"
        with patch.object(pool, "MEMINFO", meminfo):
            meminfo.write_text(f"MemTotal: 1 kB\nMemAvailable: {131072 * 1024} kB\n")
            pool.check_host(self.pool)
            for changes in (dict(cpus="4-23,28-48"), dict(cpus="4-23")):
                with self.subTest(changes), self.assertRaises(ValueError):
                    pool.check_host(self.load(**changes))
            meminfo.write_text(f"MemAvailable: {131071 * 1024} kB\n")
            with self.assertRaisesRegex(ValueError, "MiB free"):
                pool.check_host(self.pool)
            with self.assertRaisesRegex(ValueError, "MiB free"), pool.share(self.pool):
                pass
            with slots.lock_cpus(slots.cores(self.pool["cpus"])):
                pass  # The refused pool released everything.

    @patch.object(pool, "check_host")
    def test_pool_and_slots_exclude_each_other(self, _):
        slot = {**PROFILE, "gpus": []}
        with pool.share(self.pool), pool.share(self.pool):
            with self.assertRaisesRegex(RuntimeError, "another pool"), pool.share({**self.pool, "jobs": 15}):
                pass
            for other in (lambda: slots.lock_cpus({23, 47}), lambda: slots.reserve(slot, "4-5,28-29")):
                with self.assertRaisesRegex(RuntimeError, "reserved"), other():
                    pass
            with slots.reserve(slot, "0-3"):
                pass
        with slots.reserve(slot, "4-5,28-29"), self.assertRaisesRegex(RuntimeError, "reserved"), \
                pool.share(self.pool):
            pass
        with pool.share({**self.pool, "jobs": 15}):
            pass

    def test_versions_alternate(self):
        self.assertEqual(pool.interleave("xy", ["old", "new"]),
                         [("old", "x"), ("new", "x"), ("new", "y"), ("old", "y")])

    def test_run_limits_concurrency_and_stops_after_a_failure(self):
        lock, active, most, started = threading.Lock(), 0, 0, []
        ready = threading.Barrier(3, timeout=10)

        def work(item):
            nonlocal active, most
            with lock:
                active += 1
                most = max(most, active)
            ready.wait()
            with lock:
                active -= 1
            return item

        self.assertEqual(pool.run({"jobs": 3}, work, range(9)), list(range(9)))
        self.assertEqual(most, 3)

        def fail(item):
            started.append(item)
            raise RuntimeError("stop")

        with self.assertRaisesRegex(RuntimeError, "stop"):
            pool.run({"jobs": 1}, fail, range(500))
        self.assertLess(len(started), 500)

    def test_batches_share_the_places(self):
        """Two batches together never exceed the pool, and both make progress."""
        lock, active, most = threading.Lock(), 0, 0

        def work(item):
            nonlocal active, most
            with lock:
                active += 1
                most = max(most, active)
            time.sleep(0.02)
            with lock:
                active -= 1
            return item

        results = []
        threads = [threading.Thread(target=lambda: results.append(pool.run({"jobs": 3}, work, range(12))))
                   for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual((results, most), ([list(range(12))] * 2, 3))

    def test_failure_ends_the_wait_for_a_place(self):
        """The wait must end although another batch keeps every place."""
        fd = slots.take_place("pool", 1, threading.Event())
        self.addCleanup(os.close, fd)
        stop = threading.Event()
        timer = threading.Timer(0.2, stop.set)
        timer.start()
        self.assertIsNone(slots.take_place("pool", 1, stop))
        timer.join()

    def test_shared_cpuset(self):
        values = {"cpu.max": "400000 100000", "cpuset.cpus.effective": "4-23,28-47",
                  "affinity": sorted(slots.cores("4-23,28-47")), "usage_usec": 1, "process_seconds": 0,
                  "memory.max": str(4096 << 20), "memory.swap.max": "0", "memory.peak": 1, "pids.max": "4096",
                  "pids.peak": 1, "memory.events": dict(oom=0, oom_kill=0, max=0), "pids.events": {"max": 0}}
        containers.validate(values, "v1", PROFILE, self.pool["cpus"], shared=True)
        for wrong in ({}, {"cpuset.cpus.effective": "0-47"}, {"affinity": [4]}):
            with self.subTest(wrong), self.assertRaises(ValueError):
                containers.validate({**values, **wrong}, "v1", PROFILE, self.pool["cpus"], shared=bool(wrong))

    def test_versions_run_side_by_side(self):
        """One batch folder per version, each with the code of its own checkout, on the whole pool."""
        calls = []
        checkout = self.root / "old"
        (checkout / "harness").mkdir(parents=True)
        (checkout / "harness/relay_guest.py").touch()

        def job(cfg, out, image, resources, cpuset, item, *args, root, shared):
            calls.append((out.name, root, cpuset, item[2], shared))
            return dict(cpu=60.0)

        config = self.root / "config.json"
        config.write_text(json.dumps({**json.loads((ROOT / "configs/baseline/relay/pool-check.json").read_bytes()),
                                      "seeds": [1, 2]}))
        argv = ["relay_batch", "--config", str(config), "--pool", str(POOL), "--image", "x", "--out",
                str(self.root / "out"), "--versions", f"old={checkout}", f"new={ROOT}"]
        with patch.object(sys, "argv", argv), patch.object(relay_batch, "job", job), \
                patch.object(relay_batch, "build_native", side_effect=lambda *a, root, shared: str(root)), \
                patch.object(relay_batch, "prepare", return_value=[("ex279", {"depth": 9})]), \
                patch.object(relay_batch, "git", side_effect=lambda *args, root=ROOT: str(root)), \
                patch.object(pool, "check_host"), \
                patch.object(containers, "image_id", return_value="sha256:x"), patch("builtins.print"):
            relay_batch.main()
            with patch.object(relay_batch, "git", return_value=str(self.root)), \
                    patch.object(sys, "stderr"), self.assertRaises(SystemExit):
                relay_batch.main()  # A folder inside another repository.
        self.assertEqual(sorted(calls), sorted((label, root, self.pool["cpus"], seed, True) for seed in (1, 2)
                                               for label, root in (("old", checkout), ("new", ROOT))))
        for label, root in (("old", checkout), ("new", ROOT)):
            batch = json.loads((self.root / "out" / label / "batch.json").read_bytes())
            self.assertEqual((batch["pool"], batch["native"]), (self.pool, str(root)))
        summary = json.loads((self.root / "out/throughput.json").read_bytes())
        self.assertEqual((summary["runs"], summary["cpu_seconds"], summary["cpus"]), (4, 240.0, 40))


if __name__ == "__main__":
    unittest.main()

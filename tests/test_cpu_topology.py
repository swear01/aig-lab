"""Use synthetic sysfs data to verify the host-specific mixed CPU layout."""

import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from harness import slots


class CpuTopologyTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(tmp)
        self.enterContext(patch.object(slots, "CPU_ROOT", self.root))
        self.enterContext(patch.object(slots, "LOCK_ROOT", self.root / "locks"))
        self.host = self.enterContext(patch("socket.gethostname", return_value="fixture.test"))
        self.profile = dict(cpus=4, gpus=[])
        self.layout = dict(host_sha256=hashlib.sha256(b"fixture").hexdigest(), reserve_cpus="0-3",
                           p_cpus="4,6,8,10", p_siblings="5,7,9,11", e_cpus=["12-15", "16-19"])
        self.slots = [*self.layout["e_cpus"], self.layout["p_cpus"]]
        (self.root / "online").write_text("0-19")
        for cpu in range(20):
            node = self.root / f"cpu{cpu}"
            (node / "topology").mkdir(parents=True)
            pair = f"{cpu // 2 * 2}-{cpu // 2 * 2 + 1}"
            (node / "topology/thread_siblings_list").write_text(pair if cpu < 12 else str(cpu))
            cache = node / "cache/index2"
            cache.mkdir(parents=True)
            (cache / "level").write_text("2")
            (cache / "shared_cpu_list").write_text(pair if cpu < 12 else self.slots[cpu // 4 - 3])

    def test_only_configured_cpu_host_can_use_p_slot(self):
        slots.check_topology(self.profile, self.slots, self.layout)
        with self.assertRaisesRegex(ValueError, "SMT"):
            slots.check_topology(self.profile, self.slots)
        with self.assertRaises(ValueError):
            slots.check_topology(dict(self.profile, gpus=["0"]), self.slots, self.layout)
        self.host.return_value = "other"
        slots.validate_cpu_layout(self.profile, self.slots, self.layout)
        with self.assertRaisesRegex(ValueError, "another host"):
            slots.check_topology(self.profile, self.slots, self.layout)

    def test_config_must_cover_whole_layout_without_overlap(self):
        for changes in (dict(p_siblings="4,7,9,11"), dict(reserve_cpus="12-15"),
                        dict(host_sha256="bad"), dict(e_cpus=[])):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                slots.validate_cpu_layout(self.profile, self.slots, dict(self.layout, **changes))
        with self.assertRaises(ValueError):
            slots.validate_cpu_layout(self.profile, self.slots[:1], self.layout)
        with self.assertRaises(ValueError):
            slots.check_topology(self.profile, [self.layout["p_siblings"]], self.layout)

    def test_both_threads_of_same_core_cannot_be_assigned(self):
        bad = dict(self.layout, p_cpus="4-5,8,10", p_siblings="6-7,9,11")
        with self.assertRaisesRegex(ValueError, "assigned P-core"):
            slots.check_topology(self.profile, [bad["p_cpus"]], bad)

    def test_worker_rechecks_other_slots_and_reserved_cpus(self):
        for name, text, reason in (("online", "1-19", "online"), ("online", "0-20", "online"),
                                   ("cpu5/topology/thread_siblings_list", "5", "SMT"),
                                   ("cpu6/cache/index2/shared_cpu_list", "4-7", "L2"),
                                   ("cpu16/cache/index2/shared_cpu_list", "12-19", "L2")):
            with self.subTest(name=name):
                path = self.root / name
                original = path.read_text()
                path.write_text(text)
                with self.assertRaisesRegex(ValueError, reason):
                    slots.check_topology(self.profile, ["12-15"], self.layout)
                path.write_text(original)

    def test_p_slot_also_locks_its_unused_siblings(self):
        with slots.reserve(self.profile, "12-15", self.layout), \
                slots.reserve(self.profile, self.layout["p_cpus"], self.layout):
            with self.assertRaisesRegex(RuntimeError, "reserved"), \
                    slots.reserve(self.profile, self.layout["p_siblings"]):
                self.fail("sibling was not locked")
        with slots.reserve(self.profile, self.layout["p_siblings"]):
            pass

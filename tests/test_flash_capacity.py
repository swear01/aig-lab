import unittest
from unittest.mock import patch

from harness import flash_capacity
from harness.common import ROOT, fingerprint, load_config, read


class FlashCapacityTest(unittest.TestCase):
    folder = ROOT / "configs/batches"
    shared = folder / "e3-flash-shared.json"
    pilot = folder / "e3-flash-pilot.json"

    def setUp(self):
        self.cfg, self.profile = load_config(self.shared)
        self.cfg["cpusets"] = self.cfg["machines"][0]["cpusets"]
        self.policy = self.cfg["scheduling"]

    def test_track_keeps_existing_environment_and_limits(self):
        original = read(self.folder / "e3-explore-flash.json")
        shared = read(self.shared)
        del shared["scheduling"]
        self.assertEqual(shared, original)
        pilot, _ = load_config(self.pilot)
        self.assertEqual(self.policy["agents_per_slot"], 2)
        self.assertEqual(pilot["scheduling"], dict(self.policy, agents_per_slot=3))
        self.assertEqual(pilot["machines"][0]["cpusets"], self.cfg["cpusets"][:1])
        self.assertEqual(pilot["order"], original["order"][:pilot["scheduling"]["agents_per_slot"]])
        self.assertIn("configs/batches/e3-explore-flash.json", fingerprint(self.pilot, pilot))
        self.assertNotIn("scheduling", load_config(self.folder / "e3-explore.json")[0])

    def reject(self, raw):
        with patch("harness.common.read", side_effect=lambda p: raw if p == self.shared else read(p)), \
                self.assertRaises(ValueError):
            load_config(self.shared)

    def test_policy_required_fields_and_bounds(self):
        raw = read(self.shared)
        for key in self.policy:
            with self.subTest(missing=key):
                self.reject(dict(raw, scheduling={k: v for k, v in self.policy.items() if k != key}))
        for key, value in (("extra", 1), ("mode", "invalid"), ("idle_cpuset", "0"),
                           ("idle_cpuset", "16-17"), ("idle_cpus", 1.0), ("idle_cpus", 0),
                           ("idle_cpus", float("nan")), ("agents_per_slot", True),
                           ("agents_per_slot", 1.5), ("host_reserve_mib", -1), ("update_seconds", 0)):
            with self.subTest(key=key, value=value):
                self.reject(dict(raw, scheduling={**self.policy, key: value}))

    def test_only_flash(self):
        raw = read(self.shared)
        other = read(self.folder / "e3-explore.json")["models"]
        for models in (other, {**raw["models"], **other}, {"flash": next(iter(other.values()))}):
            self.reject(dict(raw, models=models))

    def test_admission_caps_by_memory_and_compute_slots(self):
        with patch.object(flash_capacity, "available_mib", return_value=123 * 1024):
            decision = flash_capacity.admission(self.cfg, self.profile)
            self.assertEqual((decision["requested_agents"], decision["agents"]), (8, 6))
            self.assertEqual(decision["available_mib"], 123 * 1024)
            self.assertEqual(decision["memory_mib"], self.profile["memory_mib"])
            pilot, _ = load_config(self.pilot)
            pilot["cpusets"] = pilot["machines"][0]["cpusets"]
            self.assertEqual(flash_capacity.admission(pilot, self.profile)["agents"], 3)

    def test_live_guard_rechecks_headroom_for_replacement(self):
        floor = self.policy["host_reserve_mib"] + self.profile["memory_mib"]
        with patch.object(flash_capacity, "available_mib", side_effect=[floor, floor - 1, floor - 1]):
            self.assertEqual(flash_capacity.admission(self.cfg, self.profile)["agents"], 1)
            with self.assertRaisesRegex(RuntimeError, "insufficient host memory"):
                flash_capacity.check_memory(self.policy, self.profile)
            with self.assertRaisesRegex(RuntimeError, "insufficient host memory"):
                flash_capacity.admission(self.cfg, self.profile)

    def test_meminfo_rounds_down_and_rejects_missing_or_invalid_data(self):
        with patch("pathlib.Path.read_text", return_value="MemFree: 0 kB\nMemAvailable: 2047 kB\n"):
            self.assertEqual(flash_capacity.available_mib(), 1)
        for invalid in ("MemFree: 1024 kB", "MemAvailable: 123 B", "MemAvailable: n/a kB"):
            with patch("pathlib.Path.read_text", return_value=invalid), self.assertRaises(RuntimeError):
                flash_capacity.available_mib()

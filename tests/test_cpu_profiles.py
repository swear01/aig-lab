"""Only the registered CPU host may overcommit. Keep its resource profiles separate."""

import unittest
from unittest.mock import patch

from harness import common, compare, versions
from harness.common import ROOT, fingerprint, load_config, read

ORIGINAL = ROOT / "configs/batches/e3-cpu-mixed.json"
OVERCOMMIT = ROOT / "configs/batches/e3-cpu-overcommit.json"


class CpuProfiles(unittest.TestCase):
    def test_new_cap_only_in_new_host_profile(self):
        old, baseline = load_config(ORIGINAL)
        new, profile = load_config(OVERCOMMIT)
        self.assertEqual((baseline["memory_mib"], profile["memory_mib"]), (7509, 12288))
        self.assertEqual(new["models"], old["models"])
        self.assertEqual(new["cpu_layout"], old["cpu_layout"])
        self.assertEqual(new["machines"], old["machines"])
        self.assertNotIn("overcommit", old["host_guard"])
        self.assertIn(str(ORIGINAL.relative_to(ROOT)), fingerprint(OVERCOMMIT, new))

    def test_profile_guard_and_registered_host_are_bound(self):
        original, changed = read(ORIGINAL), read(OVERCOMMIT)
        for path, cfg in (
            (ORIGINAL, changed),
            (ORIGINAL, dict(original, host_guard=changed["host_guard"])),
            (OVERCOMMIT, dict(changed, resources=original["resources"])),
            (OVERCOMMIT, dict(changed, host_guard=original["host_guard"])),
            (OVERCOMMIT, dict(changed, cpu_layout=dict(changed["cpu_layout"], host_sha256="a" * 64))),
            (OVERCOMMIT, dict(changed, machines=[dict(changed["machines"][0], host="elsewhere")]))
        ):
            with self.subTest(path=path), patch.object(common, "read", side_effect=lambda p: cfg if p == path else read(p)):
                with self.assertRaisesRegex(ValueError, "CPU host"):
                    load_config(path)

    def test_preexisting_audit_supplies_memory_through_frozen_run(self):
        batch = dict(host_guard={}, resources="file", source={"file": "digest"})
        run = dict(resources=dict(sha256="digest", profile=dict(memory_mib=7509)))
        row = {}
        compare.cpu_memory(batch, row, run)
        self.assertEqual(row["memory_mib"], 7509)
        with self.assertRaisesRegex(ValueError, "memory profile"):
            compare.cpu_memory(batch, dict(memory_mib=12288), run)
        with self.assertRaisesRegex(ValueError, "memory profile"):
            compare.cpu_memory(dict(batch, source={"file": "other"}), row, run)

    def test_memory_limits_separate_in_effort_version_and_pool(self):
        low = dict(state="verified", effort="low", host="h", mode="cpu", slot_type="E", profile="old",
                   memory_mib=7509, scheduling_mode="dedicated", image="i", prompt_sha256="p", task_sha256="t",
                   truth="x", timeout=10, served=["m"], children=2, provider_retry=dict(max_retries=3), solutions=[])
        high = dict(low, memory_mib=12288, profile="new")
        pair = compare.compare("case", "m", low, dict(high, effort="high"))
        self.assertEqual(pair["state"], "environment_mismatch")
        self.assertEqual((pair["a_memory_mib"], pair["b_memory_mib"]), (7509, 12288))
        mixed = versions.compare("case", "m", {}, [low], [high], 64)
        self.assertIn("memory_mib", mixed["mismatch"])
        self.assertNotIn("points", mixed)
        pairs = [versions.compare(k, "m", {}, [r], [r], 64) for k, r in (("a", low), ("b", high))]
        self.assertEqual(versions.summarize(pairs[:1])["memory_mib"], 7509)
        with self.assertRaisesRegex(ValueError, "memory limits"):
            versions.summarize(pairs)
        arms = [dict(batch=dict(id=r["profile"], host="h", depth=64), commit="abc", cases={"case": {}},
                     rows={("case", "m"): r}) for r in (low, high)]
        with patch.object(versions, "arm", side_effect=arms), self.assertRaisesRegex(ValueError, "resource profiles"):
            versions.pool(["a", "b"], ORIGINAL, "E")

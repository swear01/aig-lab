"""Historical and normalized submission rules are different comparison conditions."""

import shutil
import unittest

from harness import versions
from bench import run
from harness.common import ROOT, SUBMISSION_POLICY, dump, read, submission_policy
import test_compare
import test_versions


class SubmissionPolicyTests(unittest.TestCase):
    def test_unmarked_gpu_source_requires_all_submission_hashes(self):
        paths = ("bench/loop.py", "bench/verify.py", "harness/bridge.py")
        source = {name: run.digest((ROOT / name).read_bytes()) for name in paths}
        self.assertEqual(submission_policy(dict(source=source)), SUBMISSION_POLICY)
        for name in paths:
            self.assertEqual(submission_policy(dict(source={**source, name: "older"})), "legacy-unspecified")
        with self.assertRaises(ValueError):
            submission_policy(dict(submission_policy=""))

    def fixture(self, cls):
        fixture = cls()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        return fixture

    def test_effort_comparison_preserves_legacy_and_rejects_mixing(self):
        fx = self.fixture(test_compare.CompareTests)
        self.assertEqual(fx.pair(0)["a_submission_policy"], "legacy-unspecified")
        dump(fx.b / "batch.json", dict(submission_policy=SUBMISSION_POLICY))
        pair = fx.pair(1)
        self.assertEqual(pair["state"], "environment_mismatch")
        self.assertNotIn("b_minus_a_ands", pair)
        dump(fx.a / "batch.json", dict(submission_policy=SUBMISSION_POLICY))
        self.assertEqual(fx.pair(0)["b_submission_policy"], SUBMISSION_POLICY)
        dump(fx.run_path, dict(read(fx.run_path), submission_policy="other"))
        with self.assertRaisesRegex(ValueError, "submission policy"):
            fx.pair(1)

    def test_versions_disallow_mixed_pairs_replicas_and_summaries(self):
        fx = self.fixture(test_versions.VersionTests)
        old = fx.export(0)[0]
        extra = shutil.copytree(fx.base / "e1", fx.base / "replica")
        path = extra / "batch.json"
        dump(path, dict(read(path), id="replica"))
        for version in ("e1", "e0"):
            path = fx.base / version / "batch.json"
            dump(path, dict(read(path), submission_policy=SUBMISSION_POLICY))
            if version == "e1":
                pairs, summary, _ = fx.export(1)
                self.assertEqual(pairs[0]["mismatch"], ["submission_policy"])
                self.assertNotIn("points", pairs[0])
                self.assertIsNone(summary["overall"]["reward_difference"])
                with self.assertRaisesRegex(ValueError, "submission policies"):
                    fx.export(extra_e1=[extra])
        new = fx.export(0)[0]
        self.assertEqual(new[0]["e1_runs"][0]["submission_policy"], SUBMISSION_POLICY)
        with self.assertRaisesRegex(ValueError, "submission policies"):
            versions.summarize(old + new)

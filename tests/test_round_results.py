"""Round coverage and separate reporting of unlike hardware."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from harness.round_results import export
from harness.round_store import Store


class RoundResultsTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root / "queue", lease_seconds=60, seed=7)
        self.tasks = [("m", str(i)) for i in range(5)]
        self.out = self.root / "round-1"

    def claim(self, host="alpha"):
        return self.store.claim(host, "0-3", "a" * 40, "version", self.tasks)

    def finish(self, host="alpha", slot="E", gpu=True, memory=16384, passed=True):
        job = self.claim(host)
        self.store.complete(job["token"], dict(
            state="verified", case=job["case"], host=host, version=job["version"], model=job["alias"],
            cpu_model="cpu", slot_type=slot, mode="gpu" if gpu else "cpu", gpu="shared" if gpu else "none",
            memory_mib=memory, passed=passed, token="private", diagnostic="private", batch={"nested": "private"}))

    def test_mixed_submission_policies_block_publication(self):
        for i in range(5):
            self.finish()
        rows = self.store.results(1)
        rows[0]["submission_policy"] = "trailing-blank-normalization"
        with patch.object(self.store, "results", return_value=rows), self.assertRaisesRegex(ValueError, "policy"):
            export(self.store, 1, self.root)
        self.assertFalse(self.out.exists())

    def test_round_is_invisible_until_exactly_complete(self):
        job = self.claim()
        self.assertIsNone(export(self.store, 1, self.root))
        self.store.fail(job["token"], "private")
        self.finish()
        self.assertIsNone(export(self.store, 1, self.root))
        self.assertFalse(self.out.exists())
        self.finish("beta", passed=False)
        self.finish("gamma", "P", False, 12288)
        self.finish("gamma", "E", False, 12288)
        self.finish("gamma", "E", False, 7509)
        with ThreadPoolExecutor(max_workers=2) as pool:
            summaries = list(pool.map(lambda _: export(self.store, 1, self.root), range(2)))
        summary = json.loads((self.out / "summary.json").read_text())
        self.assertEqual(summaries, [summary, summary])
        self.assertEqual(summary["failed_attempts"], 1)
        self.assertEqual(len(summary["groups"]), 4)
        gpu, = [g for g in summary["groups"] if g["mode"] == "gpu"]
        self.assertEqual(gpu["hosts"], {"alpha": 1, "beta": 1})
        self.assertEqual((gpu["passed"], gpu["verified"], gpu["target_rate"]), (1, 2, .5))
        rows = json.loads((self.out / "usage.json").read_text())
        self.assertCountEqual([(r["alias"], r["case"]) for r in rows], self.tasks)
        self.assertTrue(all(r["cpu_model"] == "cpu" and r["cpuset"] == "0-3" for r in rows))
        self.assertEqual({p.name for p in self.out.iterdir()}, {"usage.json", "summary.md", "summary.json"})
        for path in self.out.iterdir():
            self.assertNotIn("private", path.read_text())
            self.assertFalse(path.stat().st_mode & 0o077)

    def test_reject_corrupt_coverage_pin_or_evidence(self):
        for _ in self.tasks:
            self.finish()
        rows = self.store.results(1)
        for changes in (dict(case=rows[1]["case"]), dict(case="unknown"), dict(commit="other"),
                        dict(state="invalid"), dict(memory_mib=0), dict(gpu="none"), dict(slot_type=None)):
            bad = [dict(rows[0], **changes), *rows[1:]]
            with self.subTest(changes), patch.object(self.store, "results", return_value=bad):
                with self.assertRaises(ValueError):
                    export(self.store, 1, self.root)
                self.assertFalse(self.out.exists())

    def test_models_are_kept_separate(self):
        self.tasks = [("one", "x"), ("two", "x")]
        self.finish()
        self.finish()
        report = export(self.store, 1, self.root)
        self.assertEqual([g["model"] for g in report["groups"]], ["one", "two"])

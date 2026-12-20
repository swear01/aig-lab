import csv
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from harness.common import dump, read
from harness.compare import export, main


class CompareTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.a, self.b = base / "a", base / "b"
        for root, effort, ands in ((self.a, "low", 8), (self.b, "high", 5)):
            (root / "run").mkdir(parents=True)
            dump(root / "usage.json", [dict(label="run", model="fixture", case="task", effort=effort,
                 state="verified", prompt_sha256="prompt", passed=True, ands=ands, depth=1, total=ands,
                 token_status="complete", served=["fixture"], seconds=1, first_seconds=0.5)])
            dump(root / "run/run.json", dict(case_name="task", model="fixture", requested_effort=effort,
                 host="machine", mode="cpu", resources=dict(sha256="profile"), versions=dict(image_id="image"),
                 truth_sha256="table", timeout=5, max_parallel_children=0,
                 provider_retry=dict(max_retries=3, base_delay_ms=2000)))
        self.run_path = self.b / "run/run.json"
        self.usage_path = self.b / "usage.json"

    def pair(self, status):
        out = Path(tempfile.mkdtemp(dir=self.a)) / "result"
        self.assertEqual(export(self.a, self.b, out), status)
        row, = read(out / "pairs.json")
        with (out / "pairs.csv").open() as f:
            self.assertEqual(next(csv.DictReader(f))["state"], row["state"])
        return row

    def test_complete_and_partial(self):
        row = self.pair(0)
        self.assertEqual(row["coverage"], "both")
        self.assertEqual(row["b_minus_a_ands"], -3)
        self.assertEqual(row["b_minus_a_total"], -3)
        dump(self.usage_path, [dict(read(self.usage_path)[0], token_status="lower_bound", passed=False)])
        row = self.pair(0)
        self.assertEqual(row["coverage"], "a_only")
        self.assertNotIn("b_minus_a_total", row)
        self.assertNotIn("b_minus_a_ands", row)

    def test_scheduling_mode_must_match_batch_and_peer(self):
        dump(self.b / "batch.json", dict(scheduling=dict(mode="shared_compute")))
        with self.assertRaisesRegex(ValueError, "scheduling mode"):
            self.pair(1)
        dump(self.run_path, dict(read(self.run_path), scheduling_mode="shared_compute"))
        mixed = self.pair(1)
        self.assertEqual(mixed["state"], "environment_mismatch")
        self.assertEqual((mixed["a_scheduling_mode"], mixed["b_scheduling_mode"]), ("dedicated", "shared_compute"))
        path = self.a / "run/run.json"
        dump(path, dict(read(path), scheduling_mode="shared_compute"))
        with self.assertRaisesRegex(ValueError, "scheduling mode"):
            self.pair(1)
        dump(self.a / "batch.json", dict(scheduling=dict(mode="shared_compute")))
        self.assertEqual(self.pair(0)["b_minus_a_ands"], -3)

    def test_incompatible_environments(self):
        run = read(self.run_path)
        for fields in (dict(host="other"), dict(host=None), dict(mode="gpu"), dict(mode=None),
                       dict(resources={"sha256": "other"}), dict(versions={"image_id": "other"}),
                       dict(truth_sha256="other"), dict(timeout=6), dict(max_parallel_children=1),
                       dict(provider_retry=dict(max_retries=2, base_delay_ms=2000)),
                       dict(provider_retry=dict(max_retries=3, base_delay_ms=1000)),
                       dict(provider_retry=None)):
            with self.subTest(fields=fields):
                dump(self.run_path, {**run, **fields})
                row = self.pair(1)
                self.assertEqual(row["state"], "environment_mismatch")
                self.assertNotIn("b_minus_a_seconds", row)

    def test_missing_duplicate_and_invalid(self):
        rows = read(self.usage_path)
        dump(self.usage_path, [])
        self.assertEqual(self.pair(1)["state"], "missing_or_unusable")
        dump(self.usage_path, [dict(rows[0], state="invalid")])
        self.assertEqual(self.pair(1)["state"], "missing_or_unusable")
        dump(self.usage_path, rows + rows)
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            self.pair(1)
        dump(self.usage_path, [dict(rows[0], effort="wrong")])
        with self.assertRaisesRegex(ValueError, "disagree"):
            self.pair(1)

    def test_symlink_parent(self):
        private = self.a.parent / "private"
        private.symlink_to(self.a, target_is_directory=True)

        def local_path(path):
            return private if path == "/var/tmp/aig-lab" else Path(path)

        with patch("harness.compare.Path", side_effect=local_path):
            out = private / "paired"
            args = ["compare", str(self.a), str(self.b), "--out", str(out)]
            with patch("sys.argv", args):
                self.assertEqual(main(), 0)
            self.assertTrue((self.a / "paired" / "pairs.json").is_file())
            escape = private / "outside"
            escape.symlink_to(self.b, target_is_directory=True)
            args[-1] = str(escape / "paired")
            with patch("sys.argv", args), patch("sys.stderr"), self.assertRaises(SystemExit):
                main()
            self.assertFalse((self.b / "paired").exists())

import json
from pathlib import Path
import tempfile
import unittest

from harness import compare, versions
from harness.common import ROOT, dump, load_config, read


class CpuCompareTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)

    def batch(self, name, version, effort="high", slots=("P", "E")):
        root = self.base / name
        root.mkdir()
        config = ROOT / f"configs/batches/{version}-dev.json"
        image = load_config(config)[0]["image"]["daemon_ids"][0]
        cases = ["one", "two"]
        dump(root / "batch.json", dict(id=name, host="h", cpu_model="cpu", harness_commit="abc",
             config=str(config.relative_to(ROOT)), identity=dict(daemon_id=image), order=cases, depth=64,
             cpu_layout=dict(p_cpus="4,6,8,10")))
        (root / "cases.jsonl").write_text("".join(json.dumps(dict(id=c)) + "\n" for c in cases))
        rows = []
        for case, slot in zip(cases, slots):
            rows.append(dict(case=case, model="m", effort=effort, label=case, slot_type=slot,
                             state="verified", passed=False, served=["m"], prompt_sha256="p", seconds=1))
            (root / case).mkdir()
            dump(root / case / "run.json", dict(case_name=case, model="m", requested_effort=effort,
                 host="h", cpu_model="cpu", mode="cpu", slot_type=slot, resources=dict(sha256="r"),
                 versions=dict(image_id=image), version=version, task_sha256="task", truth_sha256="t",
                 timeout=10, max_parallel_children=2, provider_retry=dict(max_retries=3), calls=[]))
        dump(root / "usage.json", rows)
        return root, config

    def test_effort_does_not_pair_opposite_slots(self):
        left, _ = self.batch("left", "e0", effort="low")
        right, _ = self.batch("right", "e0", slots=("E", "P"))
        out = self.base / "result"
        with self.assertRaisesRegex(ValueError, "--slot-type"):
            compare.export(left, right, out)
        self.assertEqual(compare.export(left, right, out, slot_type="E"), 1)
        self.assertEqual([p["state"] for p in read(out / "pairs.json")], ["missing_or_unusable"] * 2)

    def test_versions_filter_replicas_before_pooling_and_separate_cases(self):
        a, ca = self.batch("a", "e0")
        b, cb = self.batch("b", "e1")
        extra, _ = self.batch("extra", "e0", slots=("E", "P"))
        with self.assertRaisesRegex(ValueError, "--slot-type"):
            versions.export(a, b, ca, cb, self.base / "mixed")
        pairs = []
        for slot, case in (("P", "one"), ("E", "two")):
            out = self.base / slot
            self.assertEqual(versions.export(a, b, ca, cb, out, slot_type=slot), 0)
            pair, = read(out / "pairs.json")
            pairs.append(pair)
            self.assertEqual(pair["case"], case)
            self.assertEqual(read(out / "summary.json")["slot_type"], slot)
            pool = versions.pool([a, extra], ca, slot)
            self.assertEqual([r["batch"] for r in pool["rows"][case, "m"]], ["a"])
        with self.assertRaisesRegex(ValueError, "slot types"):
            versions.summarize(pairs)

    def test_audit_slot_must_match_run_even_when_filtered(self):
        root, config = self.batch("a", "e0")
        path = root / "one/run.json"
        dump(path, dict(read(path), slot_type="E"))
        with self.assertRaisesRegex(ValueError, "disagree"):
            compare.index(root, "E")
        with self.assertRaisesRegex(ValueError, "disagree"):
            versions.pool([root], config, "E")

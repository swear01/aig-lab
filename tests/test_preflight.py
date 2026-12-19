"""Evidence required before the scheduler can progress beyond smoke."""

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from harness import audit, bridge, preflight
from harness.common import ROOT, load_config


class PreflightTests(unittest.TestCase):
    def test_smoke_needs_model_and_working_tool(self):
        evidence = dict(served=["fixture"], snapshot_ok=True, outcomes={"run_python/executed": 1})
        audit.smoke_evidence(evidence)
        for incomplete in ({"served": []}, {"snapshot_ok": False},
                           {"outcomes": {}}, {"outcomes": {"delegate/returned": 1}}):
            with self.subTest(incomplete=incomplete), self.assertRaises(ValueError):
                audit.smoke_evidence({**evidence, **incomplete})

    def test_manifest_ids_cover_store_and_archive_builds(self):
        store = dict(id="sha256:a", image=dict(daemon_ids=["sha256:a", "sha256:b"]))
        archive = dict(archive="image.tar", image=dict(daemon_ids=["sha256:a", "sha256:b"]))
        self.assertEqual(preflight.manifest_ids(store), ["sha256:a"])
        self.assertEqual(preflight.manifest_ids(archive), ["sha256:a", "sha256:b"])
        with self.assertRaises(ValueError):
            preflight.manifest_ids(dict(image=dict(daemon_ids=[])))

    def test_gpu_probe_uses_profile(self):
        cpu = preflight.tool_probe({"gpus": []})
        gpu = preflight.tool_probe({"gpus": ["0", "1"]})
        for script in (cpu, gpu):
            compile(script, "probe", "exec")
        self.assertNotIn("libcuda", cpu)
        self.assertIn("libcuda", gpu)
        self.assertIn("count.value != 2", gpu)
        self.assertIn("checked.aig", gpu)

    def test_rejects_private_label_before_host_check(self):
        cfg, _ = load_config(ROOT / "configs/batches/e0-dev.json")
        first, other = cfg["order"][:2]
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            spec = {"depth": cfg["depth"]}
            record = dict(id=first, case=spec, artifacts={})
            (base / "cases.jsonl").write_text(json.dumps(record) + "\n" + json.dumps({"id": other}))

            def staged(source, out, report):
                (out / "task").mkdir()
                for name in preflight.run.PUBLIC_FILES:
                    (out / "task" / name).write_text(other)
                return spec

            with patch.object(preflight.run, "stage_task", side_effect=staged), \
                    self.assertRaisesRegex(ValueError, "private marker"):
                preflight.freeze_cases(base, cfg, base, base, {})

    def test_cases_need_reference_areas(self):
        cfg, _ = load_config(ROOT / "configs/batches/e0-dev.json")
        case = cfg["order"][0]
        spec = {"depth": cfg["depth"]}
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            record = dict(id=case, case=spec, artifacts={}, truth_sha256=preflight.run.digest(b""),
                          normalized_truth_sha256="t")
            (base / "cases.jsonl").write_text(json.dumps(record) + "\n")

            def staged(source, out, report):
                (out / "task").mkdir(parents=True)
                for name in preflight.run.PUBLIC_FILES:
                    (out / "task" / name).write_text("public")
                return spec

            for i, refs in enumerate(({}, {case: {"32": 5}}, {case: {str(cfg["depth"]): -1}})):
                with self.subTest(refs=refs), \
                        patch.object(preflight.run, "stage_task", side_effect=staged), \
                        patch.object(preflight.run, "read_file", return_value=b""), \
                        patch.object(preflight.run, "preflight"), \
                        self.assertRaisesRegex(ValueError, "reference AND"):
                    preflight.freeze_cases(base / f"out{i}", cfg | {"order": [case]}, base, base, refs)
            with patch.object(preflight.run, "stage_task", side_effect=staged), \
                    patch.object(preflight.run, "read_file", return_value=b""), \
                    patch.object(preflight.run, "preflight"):
                records = preflight.freeze_cases(base / "ok", cfg | {"order": [case]}, base, base,
                                                 {case: {str(cfg["depth"]): 7}})
            self.assertEqual(records[0]["references"], {str(cfg["depth"]): 7})
            self.assertEqual(json.loads((base / "ok/cases.jsonl").read_text())["references"],
                             {str(cfg["depth"]): 7})

    def test_wrapper_reporting_subprocess_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            script = ("import sys; print('solver started', file=sys.stderr); "
                      "print('what(): Resource temporarily unavailable')")
            cfg = dict(docker=[sys.executable, "-c", script], name="fixture", deadline=0)
            with patch.object(bridge.run, "solver_input", return_value=b""), \
                    patch.object(bridge.run, "remaining", return_value=5), \
                    patch.object(bridge, "oom_kills", return_value=0), \
                    self.assertRaisesRegex(RuntimeError, "resource failure"):
                bridge.execute(cfg, folder, {"tool": "run_python"})

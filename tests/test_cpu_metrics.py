"""CPU-only image, dispatch and monitoring checks without Docker or a GPU."""

from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from harness import driver, metrics, preflight, resume, slots
from harness.common import ROOT, dump, read


class CpuMetricsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.layout = dict(p_cpus="4,6,8,10", e_cpus=["12-15", "16-19"])
        self.batch = dict(gpu="none", cpu_layout=self.layout, host="test", cpu_model="test",
                          models={"m": dict(model="fixture", effort="test", adapter="pi")},
                          cpusets=["4,6,8,10", "12-15", "16-19"], image={"daemon_ids": ["image"]},
                          duration=10, children=0, version="e3", environment={}, provider_retry={},
                          identity=dict(daemon_id="image"), resources="fixture", preflight_seconds=1)
        self.query = self.enterContext(patch.object(slots, "gpu_status", side_effect=AssertionError("GPU query")))

    def test_cpu_image_uses_only_abc_and_yosys(self):
        task = self.root / "cases" / "example" / "task"
        task.mkdir(parents=True)
        profile = {"gpus": []}

        def local(out, checks, image, resource, cpuset):
            checks["versions"]["image_id"] = image
            checks["resources"] = dict(profile=profile)
            return [], []

        def solver(docker, limits, folder, image, deadline):
            code = (folder / "solver.py").read_text()
            self.assertNotIn("libcuda", code)
            if code == preflight.FUNCTION_CHECK:
                output = b"verified"
            else:
                self.assertIn("yosys", code)
                self.assertIn("abc", code)
                output = b"aig 3 2 0 1 1\n6\n\x02\x02"
            (folder / "solver.stdout").write_bytes(output)
            return 0

        records = [dict(id="example", normalized_truth_sha256="verified", input_count=2)]
        with patch.object(preflight.run, "local_docker", local), patch.object(preflight.run, "run_solver", solver), \
                patch.object(slots, "reserve") as reserve:
            checks = preflight.check_image(self.root, self.batch, records, profile)
        reserve.assert_called_once_with(profile, self.layout["p_cpus"], cpu_layout=self.layout)
        self.assertTrue(checks["binary_abc_yosys_positive_negative"])

    def test_freeze_and_resume_without_gpu_queries(self):
        args = SimpleNamespace(out=self.root, config=ROOT / "configs/batches/e3-explore.json",
                               inputs=None, truth_dir=None, manifest=self.root / "manifest",
                               references=self.root / "refs")
        dump(args.manifest, dict(id="image"))
        dump(args.references, dict(rule="fixture", source="fixture", references={}))
        (self.root / "cases.jsonl").touch()
        with patch("harness.preflight.subprocess.check_output", return_value=""), \
                patch.object(preflight, "fingerprint", return_value={}), \
                patch.object(preflight, "freeze_cases", return_value=[]), \
                patch.object(preflight.run, "docker_endpoint", return_value="unix:///fixture"), \
                patch.object(preflight.identity, "verify_image", return_value=self.batch["identity"]):
            batch, _ = preflight.freeze(args, self.batch, self.root)
            with self.assertRaisesRegex(ValueError, "CPU layout"):
                preflight.freeze(args, dict(self.batch, cpu_layout=None), self.root)
        self.query.assert_not_called()
        self.assertIsNone(batch["gpu_status"])
        self.assertIsNone(resume.devices(batch))
        with self.assertRaises(ValueError):
            resume.devices(dict(batch, gpu_status={"gpus": {}}))

    def test_run_records_distinguish_p_and_e_slots(self):
        dump(self.root / "batch.json", self.batch)
        for cpuset, slot_type in (("4,6,8,10", "P"), ("12-15", "E"), ("16-19", "E")):
            with self.subTest(cpuset=cpuset), patch.object(driver, "solve") as solve:
                solve.side_effect = lambda *args: args[6].update(stop_class="auto")
                self.assertEqual(driver.record_run(self.root, "m", cpuset, cpuset, self.root), "auto")
                record = read(self.root / f"m-{cpuset}-test/run.json")
                self.assertEqual((record["mode"], record["slot_type"]), ("cpu", slot_type))
        with patch.object(driver, "solve") as solve:
            self.assertEqual(driver.record_run(self.root, "m", "a", "0-3", self.root), "infrastructure_error")
            solve.assert_not_called()

    def test_cpu_measurement_survives_dispatch_halt(self):
        report = dict(mode="cpu", gpu="none", cgroup_start=dict(usage_usec=0))
        progress = self.root / "progress.json"
        dump(progress, dict(halted=False))
        with self.assertRaisesRegex(RuntimeError, "batch halted"):
            with metrics.monitor(report, dict(gpus=[]), "0", .02, None, progress):
                report["cgroup"] = dict(usage_usec=100)
                dump(progress, dict(halted=True))
                threading.Event().wait(5)
                self.fail("dispatcher halt ignored")
        self.assertIsNone(report["gpu_sampling"])
        self.assertEqual(report["cpu_interference"]["container_seconds"], .0001)
        self.query.assert_not_called()

    def test_no_implicit_gpu_fallback(self):
        for report, devices in ((dict(mode="gpu", gpu="shared"), []), (dict(mode="cpu", gpu="none"), ["0"])):
            with self.subTest(report=report), self.assertRaisesRegex(ValueError, "GPU selection"):
                with metrics.monitor(report, dict(gpus=devices), "0", 60, 1):
                    self.fail("device mismatch ignored")

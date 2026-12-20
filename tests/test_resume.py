"""Offline checks of resuming an interrupted batch."""

from concurrent.futures import Future
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from bench import run
from harness import audit, batch, driver, preflight, resume, slots
from harness.common import ROOT, dump, load_config, read


class ResumeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.batch = dict(smoke=dict(first={}), models={"m": dict(model="dummy", effort="test")}, order=["a", "b", "c", "d"],
                          cpusets=["0"], version="e0", argv=["x"], gpu_status=self.gpu(1), harness_commit="c1",
                          cases_sha256=run.digest(b"cases\n"))
        dump(self.root / "batch.json", self.batch)
        (self.root / "cases.jsonl").write_bytes(b"cases\n")
        self.digest = run.digest((self.root / "batch.json").read_bytes())
        dump(self.root / "checks.json", dict(batch=self.digest))

    def gpu(self, used, uuid="u"):
        return dict(gpus={"0": dict(uuid=uuid, name="n", memory_used_mib=used)})

    def record(self, case, stop="auto", errors=()):
        folder = self.root / f"m-{case}-test"
        folder.mkdir()
        dump(folder / "run.json", dict(batch_sha256=self.digest, case_name=case, model="dummy",
                                       requested_effort="test", stop_class=stop,
                                       infrastructure_errors=list(errors)))
        return folder

    def verify(self, **changes):
        current = dict(self.batch, argv=["y"], gpu_status=self.gpu(2))
        current.update(changes)
        with patch("harness.resume.preflight.freeze", return_value=(current, [])):
            return resume.verify_batch(SimpleNamespace(out=self.root), {})

    def test_only_volatile_fields_may_differ(self):
        self.assertEqual(self.verify(), (self.batch, self.digest))
        for change in (dict(harness_commit="c2"), dict(order=["a"]), dict(cases_sha256="0"),
                       dict(extra=None), dict(gpu_status=self.gpu(1, "other"))):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "batch differs"):
                self.verify(**change)
        self.assertFalse(list(self.root.glob(".resume-*")))

    def test_unchanged_batch_freezes_identically(self):
        config = ROOT / "configs/batches/e0-dev.json"
        cfg, profile = load_config(config)
        case, depth = "taskID", cfg["depth"]
        cfg.update(order=[case], cpusets=["0"], host="test")
        base = self.root / "live"
        task = base / "inputs/cases" / case
        task.mkdir(parents=True)
        spec = dict(inputs=1, outputs=1, depth=depth)
        dump(task / "case.json", spec)
        (task / "function.py").write_text("def f(x): return x")
        (task / "task.txt").write_text("Identity")
        (base / f"{case}.truth").write_bytes(b"10")
        record = dict(id=case, case=spec, truth_sha256=run.digest(b"10"), normalized_truth_sha256="n",
                      artifacts={"task/" + n: run.digest((task / n).read_bytes()) for n in run.PUBLIC_FILES})
        (base / "inputs/cases.jsonl").write_text(json.dumps(record) + "\n")
        dump(base / "refs.json", dict(rule="r", source="s", references={case: {str(depth): 0}}))
        dump(base / "manifest.json", dict(id=cfg["image"]["daemon_ids"][0]))
        args = SimpleNamespace(out=base / "out", config=config, inputs=base / "inputs",
                               truth_dir=base, references=base / "refs.json", manifest=base / "manifest.json")
        args.out.mkdir()
        image = dict(daemon_id=cfg["image"]["daemon_ids"][0])

        def output(command, **kwargs):
            return "" if "status" in command else "v\n"

        with patch("harness.preflight.subprocess.check_output", output), \
                patch("harness.preflight.slots.gpu_status", return_value=self.gpu(1)), \
                patch("harness.preflight.identity.verify_image", return_value=image), \
                patch("harness.preflight.run.docker_endpoint", return_value="unix:///x"), \
                patch("harness.preflight.check_image", return_value={}):
            frozen = preflight.prepare(args, cfg, profile)
            stored, _ = resume.verify_batch(args, cfg)
            self.assertEqual(stored["order"], frozen["order"])
            dump(base / "manifest.json", dict(id=image["daemon_id"], note="changed"))
            with self.assertRaisesRegex(ValueError, "tool_manifest"):
                resume.verify_batch(args, cfg)

    def test_refuses_altered_records(self):
        (self.root / "cases.jsonl").write_bytes(b"other\n")
        with self.assertRaisesRegex(ValueError, "cases.jsonl differs"):
            self.verify()
        dump(self.root / "checks.json", dict(batch="0"))
        with self.assertRaisesRegex(ValueError, "do not cover"):
            self.verify()

    def test_refuses_missing_records(self):
        for name in ("cases.jsonl", "checks.json"):
            (self.root / name).unlink()
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, f"cannot resume: no {name}"):
                self.verify()
            (self.root / "cases.jsonl").write_bytes(b"cases\n")

    def test_unreadable_record_surfaces_before_anything_changes(self):
        self.record("a", "error")
        self.record("b")
        real = resume.read

        def denied(path):
            if path.parent.name == "m-b-test":
                raise PermissionError(path)
            return real(path)

        with patch("harness.resume.read", denied), self.assertRaises(PermissionError):
            resume.set_aside(self.root, self.batch, self.digest)
        self.assertFalse((self.root / "resume.json").exists())
        self.assertFalse((self.root / "aside").exists())
        self.assertTrue((self.root / "m-a-test").is_dir())

    def test_stat_errors_are_not_absence(self):
        self.record("a")
        real = Path.stat
        for denied in ("m-a-test", "infra_error"):
            def stat(path, **kwargs):
                if path.name == denied:
                    raise PermissionError(path)
                return real(path, **kwargs)

            with self.subTest(denied=denied), patch.object(Path, "stat", stat), \
                    self.assertRaises(PermissionError):
                resume.set_aside(self.root, self.batch, self.digest)
        self.assertFalse((self.root / "resume.json").exists())

    def test_crash_between_record_and_moves(self):
        self.record("a", "error")
        self.record("b", "error")
        real = Path.rename

        def crash(path, target):
            if path.name == "m-b-test":
                raise KeyboardInterrupt
            return real(path, target)

        with patch.object(Path, "rename", crash), self.assertRaises(KeyboardInterrupt):
            resume.set_aside(self.root, self.batch, self.digest)
        self.assertTrue((self.root / "aside/m-a-test.1").is_dir())
        self.assertTrue((self.root / "m-b-test").is_dir())

        self.assertEqual(resume.set_aside(self.root, self.batch, self.digest), {})
        first, second = audit.resume_history(self.root, self.batch)
        self.assertEqual([r["aside"] for r in first["rerun"]], ["aside/m-a-test.1", "aside/m-b-test.1"])
        self.assertEqual([r["aside"] for r in second["rerun"]], ["aside/m-b-test.1"])
        self.assertEqual(second["unstarted"], ["m-a-test", "m-c-test", "m-d-test"])
        self.assertEqual([r["case"] for r in audit.aside_rows(self.root, [first, second])],
                         ["a（aside/m-a-test.1）", "b（aside/m-b-test.1）"])

    def test_completed_kept_and_others_set_aside(self):
        self.record("a")
        self.record("b", "infrastructure_error", ["GPU sampling failed"])
        (self.root / "m-c-test").mkdir()
        done = resume.set_aside(self.root, self.batch, self.digest)
        self.assertEqual(done, {"m-a-test": "auto"})
        self.assertTrue((self.root / "m-a-test/run.json").exists())
        self.assertTrue((self.root / "aside/m-b-test.1/run.json").exists())
        self.assertTrue((self.root / "aside/m-c-test.1").is_dir())
        self.assertFalse((self.root / "m-b-test").exists())
        entry, = read(self.root / "resume.json")
        self.assertEqual([r["label"] for r in entry["rerun"]], ["m-b-test", "m-c-test"])
        self.assertIn("GPU sampling failed", entry["rerun"][0]["reason"])
        self.assertEqual(entry["rerun"][1]["reason"], "no run record")
        self.assertEqual(entry["unstarted"], ["m-d-test"])

        # A second interruption keeps the earlier set-aside dir and appends to the history.
        self.record("b", "error")
        self.record("c", "timeout")
        self.assertEqual(resume.set_aside(self.root, self.batch, self.digest),
                         {"m-a-test": "auto", "m-c-test": "timeout"})
        self.assertTrue((self.root / "aside/m-b-test.2").is_dir())
        history = audit.resume_history(self.root, self.batch)
        self.assertEqual(len(history), 2)

        with patch("builtins.print"):
            audit.export(self.root, [dict(label="m-a-test", model="dummy", state="verified", passed=False)])
        self.assertEqual(read(self.root / "summary.json")["resumes"], history)
        self.assertIn("m-b-test　stop class error", (self.root / "summary.md").read_text())

        # Set-aside runs are not scored, but their retries and memory exhaustion stay listed.
        old = self.root / "aside/m-b-test.1"
        record = read(old / "run.json")
        dump(old / "run.json", dict(record, provider_retries=[dict(event="start")],
                                    memory_events=dict(oom=1, oom_kill=1, max=0), cgroup={"pids.peak": 3}))
        with patch("builtins.print"):
            audit.export(self.root, [dict(label="m-a-test", case="a", model="dummy", state="verified",
                                          passed=False)])
        summary = read(self.root / "summary.json")
        self.assertEqual((summary["planned"], summary["provider_retries"]["dummy"]["exhausted"]), (1, 1))
        self.assertEqual(summary["memory_event_runs"], {"dummy": 1})
        self.assertEqual(summary["memory_runs"][0]["case"], "b（aside/m-b-test.1）")

        (self.root / "aside/m-z-test.1").mkdir()
        with self.assertRaisesRegex(ValueError, "without a resume record"):
            audit.resume_history(self.root, self.batch)
        (self.root / "aside/m-z-test.1").rmdir()
        (self.root / "aside/m-c-test.1").rmdir()
        with self.assertRaisesRegex(ValueError, "missing or invalid"):
            audit.resume_history(self.root, self.batch)

    def test_marker_forces_rerun_and_foreign_record_refused(self):
        (self.record("a") / "infra_error").write_text("x")
        self.assertEqual(resume.set_aside(self.root, self.batch, self.digest), {})
        self.record("a")
        self.record("b", "infrastructure_error", ["x"])
        with self.assertRaisesRegex(ValueError, "another batch"):
            resume.set_aside(self.root, self.batch, "0")
        self.assertTrue((self.root / "m-b-test").exists())

    def test_bad_partial_wave_halts_before_smoke_check(self):
        self.batch["models"]["other"] = dict(model="second", effort="test")
        self.batch["smoke"]["first"] = dict(m="m-a-test", other="other-a-test")
        with patch("harness.batch.smoke.check_run") as check, patch("harness.batch.ProcessPoolExecutor") as pool:
            with self.assertRaisesRegex(RuntimeError, "resume halted: m-a-test has status infrastructure_error"):
                batch.dispatch(self.root, self.batch, self.root, {"m-a-test": "infrastructure_error"})
            check.assert_not_called()
            pool.assert_not_called()
        self.assertTrue(read(self.root / "progress.json")["halted"])

    def test_dispatcher_interruption_is_infrastructure_and_reruns(self):
        self.batch.update(host="fixture", cpu_model="test", duration=10, children=0, gpu="shared", identity={},
                          provider_retry=dict(max_retries=1, base_delay_ms=1), environment={})
        self.batch["models"]["m"].update(adapter="pi")
        dump(self.root / "batch.json", self.batch)
        progress = self.root / "progress.json"
        dump(progress, dict(halted=False))

        def interrupted(out, *args):
            with patch.object(driver.monitoring, "sample_gpu"), \
                    driver.monitoring.monitor({}, {"gpus": ["0"]}, "0", .02, 1, progress):
                dump(progress, dict(halted=True))
                threading.Event().wait(5)
                self.fail("dispatcher halt ignored")

        with patch.object(driver, "solve", side_effect=interrupted):
            status = driver.record_run(self.root, "m", "a", "0", self.root)
        self.assertEqual(status, "infrastructure_error")
        record = read(self.root / "m-a-test/run.json")
        self.assertEqual(record["stop_class"], status)
        self.assertIn("batch halted by dispatcher", record["infrastructure_errors"][0])
        done = resume.set_aside(self.root, self.batch, record["batch_sha256"])
        self.assertEqual(done, {})
        self.assertEqual(read(self.root / "resume.json")[0]["rerun"][0]["label"], "m-a-test")

    def test_dispatch_skips_completed(self):
        with patch("harness.batch.ProcessPoolExecutor") as factory, patch("builtins.print"):
            pool = factory.return_value.__enter__.return_value

            def completed(*args):
                future = Future()
                future.set_result("auto")
                return future

            pool.submit.side_effect = completed
            batch.dispatch(self.root, self.batch, self.root, {"m-a-test": "timeout", "m-c-test": "auto"})
        self.assertEqual([c.args[3] for c in pool.submit.call_args_list], ["b", "d"])
        progress = read(self.root / "progress.json")
        self.assertEqual((len(progress["done"]), progress["pending"], progress["halted"]), (4, 0, False))

        dump(self.root / "progress.json", dict(halted=True))
        with patch("harness.batch.ProcessPoolExecutor"):
            batch.dispatch(self.root, self.batch, self.root, {f"m-{c}-test": "auto" for c in "abcd"})
        self.assertFalse(read(self.root / "progress.json")["halted"])

    def test_batch_locks(self):
        with patch("harness.slots.LOCK_ROOT", self.root / "locks"):
            with slots.batch_lock(self.root, "dispatch"):
                with self.assertRaisesRegex(RuntimeError, "still running"), \
                        slots.batch_lock(self.root, "dispatch"):
                    pass

            def resumable(*args):
                with self.assertRaisesRegex(RuntimeError, "still running"), \
                        slots.batch_lock(self.root, "workers"):
                    pass
                return "auto"

            # Two workers share the lock, and a resume cannot take it while either runs.
            with slots.batch_lock(self.root, "workers", shared=True), \
                    patch("harness.driver.record_run", side_effect=resumable):
                self.assertEqual(driver.execute(self.root, "m", "a", "0", self.root), "auto")
            with slots.batch_lock(self.root, "workers"):
                pass

    def test_standalone_smoke_flags_removed(self):
        for mode in (["--after-smoke", "s"], ["--smoke"]):
            argv = ["batch", "--config", "c", "--inputs", "i", "--manifest", "m", "--truth-dir", "t",
                    "--references", "r", "--resume", str(self.root), *mode]
            with self.subTest(mode=mode), patch("sys.argv", argv), patch("sys.stderr"), \
                    self.assertRaises(SystemExit):
                batch.main()


if __name__ == "__main__":
    unittest.main()

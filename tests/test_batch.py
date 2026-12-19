import json
from concurrent.futures import Future
from contextlib import contextmanager
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from harness import batch, driver
from harness.common import dump, ROOT, host_config, load_config, read


class BatchTest(unittest.TestCase):
    def setUp(self):
        self.config = ROOT / "configs/batches/e0-dev.json"
        self.cfg, self.profile = load_config(self.config)
        self.raw = read(self.config)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def raw_config(self, raw):
        return patch("harness.common.read", side_effect=lambda path: raw if path == self.config else read(path))

    def test_config_fails_closed(self):
        for key, value in [("resources", "configs/resources/smoke.json"), ("gpu", True),
                           ("order", []), ("duration", 0), ("children", -1),
                           ("provider_retry", None), ("provider_retry", dict(max_retries=3)),
                           ("provider_retry", dict(max_retries=-1, base_delay_ms=2000)),
                           ("provider_retry", dict(max_retries=3, base_delay_ms=2.5))]:
            with self.subTest(key=key), self.raw_config({**self.raw, key: value}):
                with self.assertRaises(ValueError):
                    load_config(self.config)
        self.raw["models"][next(iter(self.raw["models"]))]["model"] = "FABLE"
        with self.raw_config(self.raw), self.assertRaises(ValueError):
            load_config(self.config)

    def test_gpu_query_timeout_required_and_positive(self):
        cfg = {k: v for k, v in self.raw.items() if k != "gpu_query_seconds"}
        with self.raw_config(cfg), self.assertRaises(ValueError):
            load_config(self.config)
        for value in (0, -1, 2.5, True, None):
            with self.subTest(value=value), self.raw_config({**self.raw, "gpu_query_seconds": value}), \
                    self.assertRaises(ValueError):
                load_config(self.config)

    def test_provider_retry_required(self):
        cfg = {k: v for k, v in self.raw.items() if k != "provider_retry"}
        with self.raw_config(cfg), self.assertRaises(ValueError):
            load_config(self.config)
        retries = {json.dumps(read(path)["provider_retry"], sort_keys=True)
                   for path in (ROOT / "configs/batches").glob("*.json")}
        self.assertEqual(len(retries), 1)

    def test_model_id_types(self):
        model = next(iter(self.raw["models"].values()))
        for field, value in (("model", None), ("provider", 1), ("allowed_responses", [None])):
            with self.subTest(field=field), patch.dict(model, {field: value}), \
                    self.raw_config(self.raw), self.assertRaises(ValueError):
                load_config(self.config)

    def test_smoke_required(self):
        with self.assertRaises(FileNotFoundError):
            batch.require_smoke(self.root, self.root, self.config, self.cfg, self.root)

    def test_old_smoke_without_gpu_query_key_is_rejected(self):
        old = {k: v for k, v in self.cfg.items() if k != "order"}
        old.update(mode="smoke", order=[self.cfg["smoke_case"]], source="x", reference_areas={"sha256": "x"})
        del old["gpu_query_seconds"]
        refs = self.root / "refs.json"
        refs.write_text("{}")
        with patch("harness.batch.read", return_value=old), patch("harness.batch.fingerprint", return_value="x"), \
                patch("harness.batch.run.digest", return_value="x"), self.assertRaisesRegex(ValueError, "smoke does not cover"):
            batch.require_smoke(self.root, self.root, self.config, self.cfg, refs)

    def test_slow_sampler_shutdown_does_not_spend_archive_budget(self):
        clock = [100.0]
        calls = {}

        @contextmanager
        def slow_monitor(*args):
            yield
            clock[0] += 3 * self.cfg["archive_seconds"]

        def measure(docker, name, deadline, profile, cpuset):
            calls["measure"] = deadline
            return {"usage_usec": 1}

        report = {"cgroup_start": {"usage_usec": 0}}
        with patch("harness.driver.monitoring.monitor", slow_monitor), \
                patch("harness.driver.adapters.harness", return_value={"finish": "stop"}), \
                patch("harness.driver.slots.measure", measure), \
                patch("harness.driver.slots.memory_events", return_value={}), \
                patch("harness.driver.time.monotonic", lambda: clock[0]):
            metrics, cleanup = driver.monitored(self.root, self.cfg, report, [], "n", {}, "0", "p", 1e9, 90.0)
        self.assertEqual(calls["measure"], 100.0 + self.cfg["archive_seconds"])
        self.assertEqual(cleanup, clock[0] + self.cfg["archive_seconds"])
        self.assertGreater(cleanup - clock[0], 0)
        self.assertEqual(report["elapsed"], 10.0)

    def test_prompt_follows_config(self):
        for f in driver.run.PUBLIC_FILES:
            (self.root / f).write_text(f)
        self.cfg.update(duration=123, children=0)
        text = driver.prompt_for(self.cfg, self.root)
        self.assertIn("123 seconds", text)
        self.assertNotIn("delegate", text)
        self.assertNotIn(str(self.root), text)

    def test_dispatch_concurrent_and_stops_on_failure(self):
        self.cfg["cpusets"] = self.cfg["machines"][0]["cpusets"][:2]
        with patch("harness.batch.ProcessPoolExecutor") as factory:
            pool = factory.return_value.__enter__.return_value
            failed, success = Future(), Future()
            failed.set_result("infrastructure_error")
            success.set_result("auto")
            pool.submit.side_effect = [failed, success]
            with self.assertRaises(RuntimeError):
                batch.dispatch(self.root, self.cfg, self.root)
            self.assertEqual([c.args[-2] for c in pool.submit.call_args_list], self.cfg["cpusets"])
            self.assertTrue(read(self.root / "progress.json")["halted"])

    def test_single_host_dispatches_all_cases(self):
        with patch.dict("os.environ", AIG_HOST_1="first", AIG_HOST_2="second"):
            local = host_config(self.cfg, "first")
            with self.assertRaisesRegex(ValueError, "not in the batch"):
                host_config(self.cfg, "second")
        self.assertEqual(local["order"], self.cfg["order"])
        self.assertEqual(local["cpusets"], self.cfg["machines"][0]["cpusets"])

        def completed(*args):
            result = Future()
            result.set_result("auto")
            return result

        with patch("harness.batch.ProcessPoolExecutor") as factory, patch("builtins.print"):
            pool = factory.return_value.__enter__.return_value
            pool.submit.side_effect = completed
            batch.dispatch(self.root, local, self.root)
        factory.assert_called_once_with(max_workers=len(local["cpusets"]))
        jobs = [c.args for c in pool.submit.call_args_list]
        self.assertEqual([(job[3], job[2]) for job in jobs],
                         [(case, key) for case in self.cfg["order"] for key in self.cfg["models"]])
        self.assertEqual([job[4] for job in jobs[:len(local["cpusets"])]], local["cpusets"])

    def test_multi_host_assignment_follows_machine_order(self):
        slot = self.cfg["machines"][0]
        self.cfg["machines"] = [dict(slot, host=name) for name in ("second", "first")]
        second, first = (host_config(self.cfg, h) for h in ("second", "first"))
        self.assertEqual(second["order"], self.cfg["order"][::2])
        self.assertEqual(first["order"], self.cfg["order"][1::2])
        self.assertFalse(set(first["order"]) & set(second["order"]))

    def test_unfinished_call_is_reported_separately(self):
        folder = self.root / "call-example"
        folder.mkdir()
        dump(folder / "started.json", {"id": folder.name, "tool": "run_python"})
        for stop in ("auto", "timeout"):
            report = dict(stop_class=stop, infrastructure_errors=[])
            driver.collect(self.root, report)
            self.assertEqual(report["calls"], [])
            self.assertEqual(report["interrupted_calls"][0]["id"], folder.name)
            self.assertEqual(bool(report["infrastructure_errors"]), stop != "timeout")

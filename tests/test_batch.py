import json
from concurrent.futures import Future
from contextlib import contextmanager
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from harness import batch, driver, preflight, smoke
from harness.common import dump, ROOT, host_config, label, load_config, read


class BatchTest(unittest.TestCase):
    def setUp(self):
        self.config = ROOT / "configs/batches/e0-dev.json"
        self.cfg, self.profile = load_config(self.config)
        self.cfg["smoke"] = dict(first={})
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

    def test_host_interpreter_required_and_enforced(self):
        cfg = {k: v for k, v in self.raw.items() if k != "python"}
        with self.raw_config(cfg), self.assertRaises(ValueError):
            load_config(self.config)
        for value in ("python3", "", None):
            with self.subTest(value=value), self.raw_config({**self.raw, "python": value}), \
                    self.assertRaises(ValueError):
                load_config(self.config)
        preflight.check_interpreter(dict(python=sys.executable))
        with self.assertRaisesRegex(ValueError, "/elsewhere/python3"):
            preflight.check_interpreter(dict(python="/elsewhere/python3"))

    def test_model_id_types(self):
        model = next(iter(self.raw["models"].values()))
        for field, value in (("model", None), ("provider", 1), ("allowed_responses", [None])):
            with self.subTest(field=field), patch.dict(model, {field: value}), \
                    self.raw_config(self.raw), self.assertRaises(ValueError):
                load_config(self.config)

    def test_only_latest_intact_matching_first_wave_is_reused(self):
        cfg = dict(self.cfg, host="one", harness_commit="abc", identity={"config_digest": "image"},
                   config="batch", billing={k: dict(effective="api") for k in self.cfg["models"]},
                   source={"batch": "hash", self.cfg["resources"]: "profile", "configs/billing.json": "prices"})
        prior, current = self.root / "prior", self.root / "current"
        prior.mkdir()
        cfg["smoke"] = smoke.plan(prior, cfg)
        dump(prior / "batch.json", cfg)
        for name in cfg["smoke"]["first"].values():
            (prior / name).mkdir()
            dump(prior / name / "run.json", {"status": "auto"})
        self.assertIsNone(smoke.plan(current, cfg)["covered_by"])
        smoke.publish(prior, cfg, cfg["smoke"]["identity"]["effective"])
        plan = smoke.plan(current, cfg)
        self.assertEqual(plan["first"], {})
        self.assertEqual(plan["covered_by"]["batch"], "prior")
        for change in (dict(host="two"), dict(harness_commit="new"), dict(identity={"config_digest": "new"}),
                       dict(billing={k: dict(effective="subscription") for k in cfg["models"]}),
                       *(dict(source={**cfg["source"], k: "new"}) for k in cfg["source"])):
            with self.subTest(change=change):
                self.assertIsNone(smoke.plan(current, dict(cfg, **change))["covered_by"])
        (prior / name / "run.json").write_text("{}")
        self.assertIsNone(smoke.plan(current, cfg)["covered_by"])

    def test_astra_quota_before_each_run_and_on_resume(self):
        cfg, _ = load_config(ROOT / "configs/batches/e3-astra.json")
        cfg = dict(cfg, cpusets=cfg["machines"][0]["cpusets"])
        name = label(cfg, "astra", cfg["order"][0])
        for first in ({"astra": name}, {}):
            cfg["smoke"] = dict(first=first)
            decisions = [True, False] + [True] * (len(cfg["order"]) - 1)
            with patch("harness.codex_quota.record", side_effect=decisions) as quota, \
                    self.subTest(first=first), patch("harness.batch.ProcessPoolExecutor") as factory, \
                    patch("builtins.print"), patch.object(smoke, "check_run", return_value="subscription"), \
                    patch.object(smoke, "publish") as publish:
                pool = factory.return_value.__enter__.return_value
                result = Future()
                result.set_result("auto")
                pool.submit.return_value = result
                self.assertEqual(batch.dispatch(self.root, cfg, self.root), "quota_review")
                self.assertEqual(pool.submit.call_count, 1)
                self.assertEqual(publish.call_count, int(bool(first)))
                paused = read(self.root / "progress.json")
                self.assertEqual(paused, dict(done={name: "auto"}, active=[], halted=False,
                                              pending=len(cfg["order"]) - 1, awaiting_quota_review=True))
                if first:
                    dump(self.root / "smoke-passed.json", {})
                self.assertIsNone(batch.dispatch(self.root, cfg, self.root, paused["done"]))
                self.assertEqual(pool.submit.call_count, len(cfg["order"]))
                progress = read(self.root / "progress.json")
                self.assertEqual(quota.call_count, len(decisions))
                self.assertNotIn("awaiting_quota_review", progress)
                self.assertEqual(progress["pending"], 0)
                self.assertEqual(len(progress["done"]), len(cfg["order"]))

    def test_quota_blocks_first_run_and_partial_audit(self):
        cfg, _ = load_config(ROOT / "configs/batches/e3-astra.json")
        cfg = dict(cfg, cpusets=cfg["machines"][0]["cpusets"], smoke=dict(first={}))
        dump(self.root / "batch.json", cfg)
        with patch("harness.codex_quota.record", return_value=False), patch("harness.batch.ProcessPoolExecutor") as pool:
            self.assertEqual(batch.dispatch(self.root, cfg, self.root), "quota_review")
            pool.return_value.__enter__.return_value.submit.assert_not_called()
        progress = read(self.root / "progress.json")
        self.assertTrue(progress["awaiting_quota_review"])
        self.assertEqual(progress["pending"], len(cfg["order"]))
        with self.assertRaisesRegex(ValueError, "incomplete Codex"):
            batch.audit.audit(self.root, self.root)

    def test_inline_checks_do_not_block_refill(self):
        cfg = dict(self.cfg, cpusets=self.cfg["machines"][0]["cpusets"])
        cfg["smoke"] = dict(first={k: label(cfg, k, cfg["order"][0]) for k in cfg["models"]})
        slots = len(cfg["cpusets"])
        slow = Future()
        with patch("harness.batch.ProcessPoolExecutor") as factory, patch("builtins.print"), \
                patch.object(smoke, "check_run", return_value="api") as check, patch.object(smoke, "publish") as publish:
            pool = factory.return_value.__enter__.return_value

            def submit(*args):
                if pool.submit.call_count == 1:
                    return slow
                if pool.submit.call_count == slots + 1:
                    self.assertEqual(check.call_count, 1)
                    publish.assert_not_called()
                    slow.set_result("timeout")
                result = Future()
                result.set_result("auto")
                return result

            pool.submit.side_effect = submit
            batch.dispatch(self.root, cfg, self.root)
            self.assertEqual(check.call_count, len(cfg["models"]))
            publish.assert_called_once()
        self.assertEqual(len(read(self.root / "progress.json")["done"]), len(cfg["order"]) * len(cfg["models"]))

    def test_first_wave_check_failure_halts_all_slots(self):
        cfg = dict(self.cfg, cpusets=self.cfg["machines"][0]["cpusets"])
        cfg["smoke"] = dict(first={k: label(cfg, k, cfg["order"][0]) for k in cfg["models"]})
        with patch("harness.batch.ProcessPoolExecutor") as factory, patch("builtins.print"), \
                patch.object(smoke, "check_run", side_effect=ValueError("pids limit")), \
                patch.object(smoke, "publish") as publish:
            pool = factory.return_value.__enter__.return_value
            futures = [Future() for slot in cfg["cpusets"]]
            for future in futures:
                future.set_result("auto")
            pool.submit.side_effect = futures
            with self.assertRaisesRegex(RuntimeError, "halted"):
                batch.dispatch(self.root, cfg, self.root)
            publish.assert_not_called()
        progress = read(self.root / "progress.json")
        self.assertTrue(progress["halted"])
        self.assertEqual(len(progress["done"]), len(cfg["cpusets"]))
        for name in cfg["smoke"]["first"].values():
            self.assertEqual(progress["done"][name], "infrastructure_error")
            self.assertIn("pids limit", (self.root / name / "infra_error").read_text())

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

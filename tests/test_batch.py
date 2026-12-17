from concurrent.futures import Future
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
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_config_fails_closed(self):
        for key, value in [("resources", "configs/resources/smoke.json"), ("gpu", True),
                           ("order", []), ("duration", 0), ("children", -1)]:
            with self.subTest(key=key), patch("harness.common.read", return_value={**self.cfg, key: value}):
                with self.assertRaises(ValueError):
                    load_config(self.config)
        self.cfg["models"][next(iter(self.cfg["models"]))]["model"] = "FABLE"
        with patch("harness.common.read", return_value=self.cfg), self.assertRaises(ValueError):
            load_config(self.config)

    def test_model_id_types(self):
        model = next(iter(self.cfg["models"].values()))
        for field, value in (("model", None), ("provider", 1), ("allowed_responses", [None])):
            with self.subTest(field=field), patch.dict(model, {field: value}), \
                    patch("harness.common.read", return_value=self.cfg), self.assertRaises(ValueError):
                load_config(self.config)

    def test_smoke_required(self):
        with self.assertRaises(FileNotFoundError):
            batch.require_smoke(self.root, self.root, self.config, self.cfg)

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

    def test_machine_assignment_and_shared_slots(self):
        with patch.dict("os.environ", AIG_HOST_1="first", AIG_HOST_2="second"):
            first, second = (host_config(self.cfg, h) for h in ("first", "second"))
            self.assertEqual(first["order"], self.cfg["order"][::2])
            self.assertEqual(second["order"], self.cfg["order"][1::2])
            self.assertFalse(set(first["order"]) & set(second["order"]))
            with self.assertRaises(ValueError):
                host_config(self.cfg, "unknown")
        first["order"] = [first["smoke_case"]]
        with patch("harness.batch.ProcessPoolExecutor") as factory:
            pool = factory.return_value.__enter__.return_value

            def completed(*args):
                result = Future()
                result.set_result("auto")
                return result

            pool.submit.side_effect = completed
            batch.dispatch(self.root, first, self.root)
            factory.assert_called_once_with(max_workers=len(first["cpusets"]))
            self.assertEqual(pool.submit.call_count, len(first["models"]))
            self.assertEqual(len({c.args[-2] for c in pool.submit.call_args_list}), len(first["models"]))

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

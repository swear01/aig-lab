"""Exercise lease fencing and round boundaries using independent SQLite connections."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from harness.round_store import LeaseLost, Store


class RoundStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "rounds.db"
        self.store = self.open()
        self.tasks = [(alias, str(case)) for case in range(15) for alias in ("a", "b", "c")]

    def open(self):
        return Store(self.path, lease_seconds=30, seed="trial")

    @staticmethod
    def row(job):
        return dict(state="verified", host=job["host"], alias=job["alias"], version=job["version"],
                    case=job["case"], cpuset=job["cpuset"], passed=False)

    def test_parallel_claims_cover_round_once_without_barrier(self):
        with ThreadPoolExecutor(max_workers=8) as executor:
            claims = list(executor.map(lambda i: self.open().claim("h", str(i), "rev", "v", self.tasks), range(45)))
        self.assertEqual({j["round"] for j in claims}, {1})
        self.assertCountEqual([(j["alias"], j["case"]) for j in claims], self.tasks)
        self.assertCountEqual(self.store.tasks(1), self.tasks)
        self.assertIsNone(self.store.pending())
        self.assertEqual(self.store.claim("new", "0", "rev", "v", self.tasks)["round"], 2)
        self.assertEqual(self.store.pending()["pending"], 44)
        self.assertEqual(self.store.summary(1)["active"], 45)
        for job in claims:
            self.store.complete(job["token"], self.row(job))
        self.assertEqual(self.store.summary(1)["verified"], 45)
        self.assertEqual({r["cpuset"] for r in self.open().results(1)}, {str(i) for i in range(45)})

    def test_parallel_same_slot_and_same_result(self):
        with ThreadPoolExecutor(max_workers=4) as executor:
            claims = list(executor.map(lambda _: self.open().claim("h", "0", "rev", "v", self.tasks), range(4)))
            job, = filter(None, claims)
            submissions = [executor.submit(self.store.complete, job["token"], self.row(job)) for _ in range(2)]
            self.assertCountEqual([type(f.exception()) for f in submissions], [type(None), LeaseLost])
        self.assertEqual(len(self.store.results(1)), 1)

    def test_expiry_reissue_bars_late_workers_even_after_restart(self):
        with patch("harness.round_store.time.time") as now:
            now.return_value = 10
            first = self.store.claim("down", "0", "rev", "v", self.tasks)
            now.return_value = 35
            self.assertEqual(self.open().renew(first["token"]), 65)
            now.return_value = 64
            self.assertEqual(self.store.summary(1)["active"], 1)
            now.return_value = 65
            with self.assertRaises(LeaseLost):
                self.store.renew(first["token"])
            second = self.open().claim("up", "1", "rev", "v", self.tasks)
            self.assertNotEqual(first["token"], second["token"])
            self.assertEqual((first["alias"], first["case"]), (second["alias"], second["case"]))
            with self.assertRaises(LeaseLost):
                self.store.complete(first["token"], self.row(first))
            with self.assertRaises(LeaseLost):
                self.store.fail(first["token"], "old")
            self.store.complete(second["token"], self.row(second))
            self.assertEqual(self.store.results(1)[0]["host"], "up")
            self.assertEqual(self.store.failures(1)[0]["reason"], "lease expired")

    def test_new_revision_only_at_boundary_and_old_failures_recovered_separately(self):
        tasks = self.tasks[:2]
        first = self.store.claim("h", "0", "rev", "v", tasks)
        self.assertIsNone(self.store.claim("h", "1", "next", "v2", tasks))
        self.store.claim("h", "1", "rev", "v", tasks)
        self.assertEqual(self.store.claim("h", "2", "next", "v2", tasks)["round"], 2)
        self.store.fail(first["token"], "offline")
        self.assertEqual(self.store.pending()["commit"], "rev")
        self.assertEqual(self.store.claim("h", "3", "next", "v2", tasks)["round"], 2)
        retry = self.store.claim("other", "0", "rev", "v", tasks)
        self.assertEqual(retry["round"], 1)
        self.assertIsNone(self.store.claim("h", "0", "rev", "v", tasks))
        self.assertEqual(self.store.failures(1)[0]["reason"], "offline")
        self.assertEqual(self.store.results(1), [])

    def test_reproducible_round_shuffle(self):
        other = Store(self.path.with_suffix(".copy"), lease_seconds=30, seed="trial")

        def order(store, tasks):
            results = []
            for _ in range(len(self.tasks)):
                job = store.claim("h", "0", "rev", "v", tasks)
                results.append((job["alias"], job["case"]))
                store.complete(job["token"], self.row(job))
            return results

        first = order(self.store, self.tasks)
        self.assertEqual(first, order(other, self.tasks[::-1]))
        self.assertNotEqual(first, order(self.store, self.tasks))

    def test_invalid_plan_and_misbound_or_unaudited_results(self):
        for tasks in ([], [("a", "b")] * 2, [("", "b")]):
            with self.assertRaises(ValueError):
                self.store.claim("h", "0", "rev", "v", tasks)
        job = self.store.claim("h", "0", "rev", "v", self.tasks)
        with self.assertRaisesRegex(ValueError, "plan changed"):
            self.store.claim("h", "1", "rev", "v", self.tasks[:-1])
        for key in ("state", "case", "host", "version", "alias", "cpuset", "round", "commit"):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "audit row"):
                self.store.complete(job["token"], {**self.row(job), key: "wrong"})
        self.assertEqual(self.store.summary(1)["active"], 1)
        self.assertFalse(self.store.results(1))

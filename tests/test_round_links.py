"""Exercise the coordinator through four independent links and real stdio."""

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from bench import run
from harness import rounds
from harness.common import ROOT, read
from harness.round_store import Store


class RoundLinkTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.sha = "a" * 40
        self.store = Store(self.root / "queue", lease_seconds=180, seed=22)
        self.store.activate(self.sha, "e3")
        self.enterContext(patch.dict(os.environ, AIG_HOST_1="fixture"))
        self.links = []
        path = ROOT / "configs/rounds/e3.json"
        policy = read(path)
        layout = read(ROOT / policy["cpu_config"])["cpu_layout"]
        self.digests = {f"gpu{i}": h for i, h in enumerate(policy["gpu_hosts_sha256"])}
        self.digests["small"] = layout["host_sha256"]
        for host in self.digests:
            os.environ["AIG_HOST_1"] = host
            with patch.object(run, "digest", return_value=self.digests[host]):
                _, _, cfg, profile = rounds.plan(path, host)
            link = rounds.Link(self.store, self.root, host, self.sha, cfg, profile)
            link.request("ready", commit=self.sha, host=host, version="e3", cases_sha256="f"*64, cpusets=cfg["cpusets"])
            self.links.append(link)

    def complete(self, link, job):
        cfg, slot = link.cfg, job["cpuset"]
        m = cfg["models"][job["alias"]]
        row = dict(state="verified", case=job["case"], host=link.host, version="e3", model=m["model"],
                   cpu_model="test", effort=m["effort"], gpu=cfg["gpu"], mode="cpu" if "host_guard" in cfg else "gpu",
                   memory_mib=link.profile["memory_mib"], passed=True, run_sha256="0"*64,
                   submission_policy=rounds.SUBMISSION_POLICY,
                   slot_type="P" if slot == cfg.get("cpu_layout", {}).get("p_cpus") else "E")
        link.request("complete", token=job["token"], row=row)

    def test_reserved_gpu_slot_cannot_be_claimed(self):
        link = self.links[0]
        original = link.cfg
        selected = ["20-23", "24-27", "28-31"]
        link.ready = False
        link.request("ready", commit=self.sha, host=link.host, version="e3", cases_sha256="f"*64,
                     cpusets=selected)
        self.assertEqual(link.cfg["cpusets"], selected)
        self.assertEqual(link.cfg["machines"][0]["cpusets"], selected)
        self.assertEqual(len(original["cpusets"]), 4)
        with self.assertRaisesRegex(ValueError, "unregistered"):
            link.request("claim", cpuset="16-19")
        for slot in selected:
            self.assertEqual(link.request("claim", cpuset=slot)["job"]["cpuset"], slot)
        self.assertEqual(self.store.summary(1)["active"], 3)

    def test_reject_partial_cores_duplicates_and_cpu_only_override(self):
        for requested in ([], ["21-24"], ["20-23", "20-23"], ["20-31"]):
            with self.assertRaises(ValueError):
                rounds.select_slots(self.links[0].cfg, requested)
        with self.assertRaises(ValueError):
            rounds.select_slots(self.links[-1].cfg, ["12-15"])

    def test_four_hosts_one_report_next_round_before_last_result(self):
        held = None
        for i in range(45):
            link = self.links[i % len(self.links)]
            job = link.request("claim", cpuset=link.cfg["cpusets"][i % len(link.cfg["cpusets"])])["job"]
            self.assertEqual(job["round"], 1)
            if i == 43:
                held = link, job
            else:
                self.complete(link, job)
        second = self.links[0].request("claim", cpuset="16-19")["job"]
        self.assertEqual(second["round"], 2)
        self.assertFalse((self.root / "round-1").exists())
        self.complete(*held)
        report = read(self.root / "round-1/summary.json")
        self.assertEqual(report["verified"], 45)
        self.assertEqual(report["submission_policy"], rounds.SUBMISSION_POLICY)
        self.assertEqual({(g["mode"], g["slot_type"], g["memory_mib"]) for g in report["groups"]},
                         {("gpu", "E", 16384), ("cpu", "P", 12288), ("cpu", "E", 12288)})

    def test_fenced_loss_and_independent_link(self):
        a, b = self.links[:2]
        j = a.request("claim", cpuset="16-19")["job"]
        with self.assertRaises(ValueError):
            b.request("renew", token=j["token"])
        a.request("fail", token=j["token"], reason="infrastructure_error")
        x = b.request("claim", cpuset="16-19")["job"]
        self.assertEqual((j["case"], j["alias"]), (x["case"], x["alias"]))
        with self.assertRaises(ValueError):
            self.complete(a, j)
        self.complete(b, x)
        with self.assertRaises(ValueError):
            self.store.bind(self.sha, "0"*64)

    def test_pressure_budget_stops_only_the_affected_host(self):
        small, gpu = self.links[-1], self.links[0]
        attempts = small.cfg["host_guard"]["overcommit"]["max_retries"]
        keys = []
        for n in range(attempts + 1):
            job = small.request("claim", cpuset="12-15")["job"]
            keys.append((job["alias"], job["case"]))
            answer = small.request("fail", reason="host_memory_pressure", token=job["token"])
            self.assertEqual(answer["retry"], n < attempts)
        self.assertEqual(len(set(keys)), 1)
        alternate = small.request("claim", cpuset="12-15")["job"]
        self.assertNotEqual(keys[0], (alternate["alias"], alternate["case"]))
        recovered = gpu.request("claim", cpuset="16-19")["job"]
        self.assertEqual(keys[0], (recovered["alias"], recovered["case"]))
        self.complete(gpu, recovered)

    def test_activation_prevents_old_round_creation(self):
        first = self.store.claim("a", "0", self.sha, "e3", [("a", "c"), ("a", "d")])
        self.store.activate("b"*40, "e4")
        self.assertIsNone(self.store.claim("b", "1", "b"*40, "e4", [("a", "c")]))
        self.assertEqual(self.store.claim("a", "1", self.sha, "e3", self.store.tasks(1))["round"], 1)
        self.assertIsNone(self.store.claim("a", "2", self.sha, "e3", self.store.tasks(1)))
        self.assertEqual(self.store.claim("b", "1", "b"*40, "e4", [("a", "c")])["round"], 2)
        self.assertTrue(self.store.renew(first["token"]))

    def test_malformed_transport_is_reaped_without_echoing_data(self):
        code = "import signal; print('private payload', flush=True); signal.pause()"
        with self.assertRaisesRegex(RuntimeError, "^worker sent invalid JSON$"):
            rounds.serve(self.links[0], [sys.executable, "-B", "-c", code])

    def test_stdio_round_trip_and_drain(self):
        link = self.links[0]
        link.ready = False
        (self.root / ("drain-" + link.host)).touch()
        code = """from harness.rounds import exchange
import sys
assert exchange(10,'ready',host=sys.argv[1],commit=sys.argv[2],version='e3',cases_sha256='f'*64,cpusets=['16-19'])=={}
assert exchange(10,'claim',cpuset='16-19')=={'job':None}"""
        rounds.serve(link, [sys.executable, "-B", "-c", code, link.host, self.sha])

    def test_reject_rogue_slot_and_mismatched_host_evidence(self):
        link = self.links[0]
        with self.assertRaises(ValueError):
            link.request("claim", cpuset="0-3")
        job = link.request("claim", cpuset="16-19")["job"]
        with self.assertRaises(ValueError):
            link.request("complete", token=job["token"], row={"host": "other"})
        self.assertEqual(self.store.summary(1)["active"], 1)

    def test_partial_round_cannot_reuse_different_host_or_policy(self):
        cfg = dict(self.links[0].cfg)
        cfg.update(harness_commit=self.sha, identity={}, config="x",
                   source={k: "a" for k in ("x", cfg["resources"], "configs/billing.json")},
                   billing={k: {"effective": "api"} for k in cfg["models"]}, round_policy={"seed": 2})
        old = self.root / "prior"
        old.mkdir()
        cfg["smoke"] = rounds.coverage(old, cfg)
        rounds.dump(old / "batch.json", cfg)
        records = {}
        for key in cfg["models"]:
            folder = old / key
            folder.mkdir()
            (folder / "run.json").write_text("{}")
            records[key] = dict(path=f"{key}/run.json", sha256=run.digest(b"{}"))
        proof = dict(batch=old.name, batch_sha256=run.digest((old / "batch.json").read_bytes()),
                     effective=cfg["smoke"]["identity"]["effective"], attempts=records)
        rounds.dump(old / "smoke-passed.json", proof)
        rounds.dump(rounds.smoke.index(old, cfg["host"]), proof)
        new = self.root / "new"
        self.assertEqual(rounds.coverage(new, cfg)["covered_by"], proof)
        self.assertIsNone(rounds.coverage(new, rounds.select_slots(cfg, ["20-23"]))["covered_by"])
        self.assertIsNone(rounds.coverage(new, dict(cfg, round_policy={"seed": 3}))["covered_by"])
        self.assertIsNone(rounds.coverage(new, dict(cfg, host="elsewhere"))["covered_by"])
        (folder / "infra_error").touch()
        self.assertIsNone(rounds.coverage(new, cfg)["covered_by"])

    def test_orphaned_worker_stops_before_invoking_model(self):
        from harness import metrics
        path = self.root / "progress.json"
        rounds.dump(path, dict(halted=False, lease_deadline=0))
        with self.assertRaisesRegex(RuntimeError, "lease no longer"):
            with metrics.monitor(dict(mode="cpu", gpu="none"), {"gpus": []}, "0", 1, None, path):
                self.fail("expired slot entered client")

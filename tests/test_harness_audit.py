"""Offline checks of archive integrity, scoring, resource errors and token accounting."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from bench import resources, run
from bench.verify import verify
from harness import audit, smoke, timing
from harness.common import ROOT, dump, public_text, read, render_prompt, task_statement


class AuditTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = out = Path(tmp.name)
        self.folder = folder = out / "fixture-taskID-test"
        (folder / "root").mkdir(parents=True)
        (folder / "task").mkdir()
        task = {"inputs": 1, "outputs": 1, "depth": 1}
        truth = b"10"
        (out / "taskID.truth").write_bytes(truth)
        dump(folder / "task/case.json", task)
        (folder / "task/function.py").write_text("def f(x): return x")
        (folder / "task/task.txt").write_text("Identity")
        public = {"task/" + n: run.digest((folder / "task" / n).read_bytes()) for n in run.PUBLIC_FILES}
        environment = read(ROOT / "configs/versions/e0/environment.json")
        task_text = read(ROOT / "configs/task.json")
        image = read(ROOT / "configs/versions/e0/image.json")
        prompt = render_prompt(environment, task_text, 5, 0, public_text(folder / "task"))
        (folder / "public.txt").write_text(prompt)
        (folder / "root/prompt.txt").write_text(prompt)
        dump(folder / "config.json", dict(environment=environment))
        (folder / "root/stderr").write_text('AIG_TOOLS=["run_python","submit"]\n')
        case = dict(id="taskID", case=task, artifacts=public, truth_sha256=run.digest(truth))
        (out / "cases.jsonl").write_text(json.dumps(case) + "\n")
        model = dict(model="dummy", adapter="pi", effort="test", allowed_responses=["dummy"])
        config = "configs/resources/smoke.json"
        profile, raw = resources.load(run.ROOT / config)
        slot = "0"
        batch = dict(models={"fixture": model}, children=0, order=["taskID"], depth=task["depth"],
                     provider_retry=dict(max_retries=3, base_delay_ms=2000),
                     duration=5, resources=config, image=image,
                     identity=dict(daemon_id=image["daemon_ids"][0], layers=image["layers"],
                                   config_digest=image["config_digest"]),
                     version="e0", environment=environment, task_text=task_text,
                     host="test", cpu_model="test", gpu="shared", cpusets=[slot],
                     source={config: run.digest(raw)}, cases_sha256=run.digest((out / "cases.jsonl").read_bytes()))
        dump(out / "batch.json", batch)
        cgroup = {"affinity": [0], "usage_usec": 0, "cpu.max": f"{int(profile['cpus']*100000)} 100000", "cpuset.cpus.effective": slot,
                  "memory.max": str(profile["memory_mib"] * 1024**2), "memory.swap.max": "0",
                  "pids.max": str(profile["pids"]), "pids.peak": 7, "pids.events": {"max": 0},
                  "memory.events": {"max": 0, "oom": 0, "oom_kill": 0}}
        graph = b"aag 1 1 0 1 0\n2\n2\n"
        call = folder / "call-one"
        call.mkdir()
        (call / "candidate.aiger").write_bytes(graph)
        event = dict(id=call.name, tool="submit", status="passed", start=1.5, end=2, child=False,
                     artifacts={"candidate.aiger": run.digest(graph)}, verdict=verify(graph, truth))
        dump(call / "result.json", event)
        (folder / "candidate.aiger").write_bytes(graph)
        usage = dict(input=5, cacheWrite=0, cacheRead=2, output=3, reasoning=2, totalTokens=10)
        dump(folder / "root/metrics.json", dict(key="fixture", child=False, requested_effort="test",
                                                finish="stop", returncode=0, end=4, model="dummy",
                                                messages=[dict(model="dummy", usage=usage)]))
        self.record = dict(version="e0", identity=batch["identity"],
                           environment_sha256=run.digest(json.dumps(batch["environment"], sort_keys=True,
                                                                    ensure_ascii=False).encode()),
                           task_sha256=run.digest(task_statement(batch["task_text"], batch["duration"],
                                                                 public_text(folder / "task")).encode()), host="test", cpu_model="test", mode="gpu",
                           gpu="shared", gpu_sampling=dict(count=1, samples=[{}]),
                           cpu_interference=dict(capacity_seconds=1), model="dummy", case_name="taskID", case=task, stop_class="auto",
                           infrastructure_errors=[], cgroup=cgroup, cgroup_start=cgroup.copy(),
                           requested_effort="test", provider_retry=batch["provider_retry"],
                           provider_retries=[], memory_events=dict(oom=0, oom_kill=0, max=0),
                           versions={"image_id": batch["identity"]["daemon_id"]}, timeout=batch["duration"],
                           start=1, elapsed=3, truth_sha256=run.digest(truth), snapshot_ok=False,
                           batch_sha256=run.digest((out / "batch.json").read_bytes()),
                           resources=dict(profile=profile, sha256=run.digest(raw), cpuset=slot),
                           max_parallel_children=0, calls=[event], interrupted_calls=[], best=event,
                           artifacts={**public, **event["artifacts"]})

        self.record.update(timing.summarize(folder, self.record, "pi"))

    def test_first_run_checks_infrastructure_without_grading_the_solver(self):
        batch = read(self.out / "batch.json")
        batch["smoke"] = dict(first={"fixture": self.folder.name})
        batch["models"]["fixture"].update(billing="api", api=dict(expected_org="personal"))
        self.record.update(billing=dict(requested="api", effective="api", organization="personal"),
                           snapshot_ok=True, stop_class="timeout", calls=[])
        self.record["cgroup"]["memory.events"] = self.record["memory_events"] = dict(max=3, oom=1, oom_kill=1)
        dump(self.folder / "run.json", self.record)
        self.assertEqual(smoke.check_run(self.out, batch, "fixture"), "api")
        for field, bad in (("billing", dict(self.record["billing"], organization="other")),
                           ("infrastructure_errors", ["docker exec failed"]), ("snapshot_ok", False),
                           ("cgroup", {**self.record["cgroup"], "pids.events": {"max": 1}}),
                           ("cgroup_start", {**self.record["cgroup_start"], "memory.max": "1"})):
            with self.subTest(field=field), self.assertRaises(ValueError):
                dump(self.folder / "run.json", {**self.record, field: bad})
                smoke.check_run(self.out, batch, "fixture")

    def test_rejects_altered_timing(self):
        self.record["timing"]["tool_total_seconds"] += 1
        self.assertIn("timing or inference differs", self.replay()["error"])

    def replay(self):
        dump(self.folder / "run.json", self.record)
        return audit.audit(self.out, self.out)[0]

    def test_replay(self):
        row = self.replay()
        self.assertEqual(row["state"], "verified", row)
        self.assertEqual((row["ands"], row["first_seconds"], row["total"]), (0, 1, 10))
        self.assertEqual(row["token_status"], "complete")
        (self.folder / "candidate.aiger").write_bytes(b"broken")
        self.assertIn("hash mismatch", self.replay()["error"])

    def test_reports_slowest_gpu_query(self):
        self.assertIsNone(self.replay()["gpu_sampling"]["slowest_query_seconds"])
        self.record["gpu_sampling"]["samples"] = [dict(queries=[dict(seconds=.5), dict(seconds=7.25)]),
                                                  dict(queries=[dict(seconds=1)])]
        self.record["gpu_sampling"]["count"] = 2
        self.assertEqual(self.replay()["gpu_sampling"]["slowest_query_seconds"], 7.25)

    def test_summary_shows_batch_version_and_host_load_peak(self):
        old = self.replay()
        self.assertEqual(old["state"], "verified", old)
        with patch("builtins.print"):
            audit.export(self.out, [old])
        text = (self.out / "summary.md").read_text()
        self.assertTrue(text.startswith("# E0 開發紀錄"))
        self.assertTrue(text.splitlines()[-1].endswith("| — |"))
        self.record["gpu_sampling"]["peak_load_average"] = [130.04, 60.0, 9.25]
        with patch("builtins.print"):
            audit.export(self.out, [self.replay()])
        self.assertTrue((self.out / "summary.md").read_text().splitlines()[-1].endswith("| 130.0/60.0/9.2 |"))
        batch = read(self.out / "batch.json")
        dump(self.out / "batch.json", dict(batch, version="e2"))
        with patch("builtins.print"):
            audit.export(self.out, [old])
        self.assertTrue((self.out / "summary.md").read_text().startswith("# E2 開發紀錄"))

    def test_counterfeit_or_late_verdict(self):
        event = self.record["calls"][0]
        event["end"] = 20
        dump(self.folder / "call-one/result.json", event)
        self.assertIn("late submission", self.replay()["error"])
        event["verdict"]["ands"] += 1
        dump(self.folder / "call-one/result.json", event)
        self.assertIn("replay differs", self.replay()["error"])

    def test_rejects_prompt_or_tools_off_the_version(self):
        (self.folder / "config.json").write_text('{"environment": {}}')
        self.assertIn("tool environment differs", self.replay()["error"])
        for name in ("public.txt", "root/prompt.txt"):
            (self.folder / name).write_text("altered")
        self.assertIn("prompt differs from the version files", self.replay()["error"])
        batch = read(self.out / "batch.json")
        dump(self.out / "batch.json", dict(batch, environment=dict(batch["environment"], tool_info="x")))
        with self.assertRaisesRegex(ValueError, "batch copy differs"):
            audit.audit(self.out, self.out)

    def test_rejects_wrong_version_or_task_hash(self):
        self.record["task_sha256"] = "0" * 64
        self.assertIn("task statement differs", self.replay()["error"])
        self.record["task_sha256"] = audit.run.digest(task_statement(
            read(ROOT / "configs/task.json"), 5, public_text(self.folder / "task")).encode())
        self.record["environment_sha256"] = "0" * 64
        self.assertIn("environment differs", self.replay()["error"])
        self.record["version"] = "e1"
        self.assertIn("wrong research version", self.replay()["error"])

    def test_infrastructure(self):
        self.record["cgroup"]["pids.events"]["max"] = 1
        self.assertIn("pids.events", self.replay()["error"])
        self.record["infrastructure_errors"] = ["exec failed"]
        self.assertIn("exec failed", self.replay()["error"])

    def test_memory_events_are_model_results(self):
        self.record["cgroup"]["memory.events"] = {"max": 5, "oom": 3, "oom_kill": 1}
        self.assertIn("memory events differ", self.replay()["error"])
        self.record["memory_events"] = dict(oom=3, oom_kill=1, max=5)
        row = self.replay()
        self.assertEqual(row["state"], "verified", row)
        self.assertEqual((row["memory_oom"], row["memory_oom_kill"], row["memory_max"]), (3, 1, 5))
        with patch("builtins.print"):
            audit.export(self.out, [row])
        self.assertEqual(read(self.out / "summary.json")["memory_event_runs"], {"dummy": 1})
        self.assertIn("| dummy | 1 |", (self.out / "summary.md").read_text())
        # Calls marked memory_exhausted and the peak process count are listed per run, with the events.
        self.assertEqual(row["pids_peak"], 7)
        self.assertEqual(row["memory_exhausted_calls"], 0)
        verified = row
        marked = read(self.folder / "call-one" / "result.json")
        dump(self.folder / "call-one" / "result.json", dict(marked, memory_exhausted=True))
        row = dict(row, **audit.memory_counts(self.folder))
        self.assertEqual(row["memory_exhausted_calls"], 1)
        with patch("builtins.print"):
            audit.export(self.out, [row])
        listed = read(self.out / "summary.json")["memory_runs"]
        self.assertEqual(listed, [dict(model="dummy", case="taskID", pids_peak=7, memory_oom=3, memory_oom_kill=1,
                                       memory_max=5, memory_exhausted_calls=1)])
        self.assertIn("| dummy | taskID | 7 | 3 | 1 | 5 | 1 |", (self.out / "summary.md").read_text())
        # The smoke no longer stops on them.
        audit.smoke_evidence(dict(verified, snapshot_ok=True))
        audit.smoke_evidence(dict(row, snapshot_ok=True, outcomes={"run_python/solver_failed": 1}))
        # Without a final cgroup read the run is still listed with what it has.
        (self.folder / "run.json").unlink()
        self.assertEqual(audit.memory_counts(self.folder), dict(memory_exhausted_calls=1))

    def test_retries_counted_for_rejected_runs(self):
        start = dict(event="start", attempt=1)
        self.record["provider_retries"] = [start, dict(event="end", success=True),
                                           start, dict(start, attempt=2), dict(event="end", success=False)]
        self.record["infrastructure_errors"] = ["model client failed"]
        row = self.replay()
        self.assertEqual(row["state"], "invalid")
        self.assertEqual((row["provider_retry_recovered"], row["provider_retry_exhausted"],
                          row["provider_retry_attempts"]), (1, 1, 3))
        with patch("builtins.print"):
            audit.export(self.out, [row])
        self.assertEqual(read(self.out / "summary.json")["provider_retries"],
                         {"dummy": dict(recovered=1, exhausted=1, attempts=3)})
        self.assertIn("| dummy | 1 | 1 | 3 |", (self.out / "summary.md").read_text())
        # A run that stopped while a retry was pending did not recover, whatever other clients did.
        self.record["provider_retries"] = [start]
        self.assertEqual(self.replay()["provider_retry_exhausted"], 1)
        helper, root = dict(start, client="child-1"), dict(start, client="root")
        self.record["provider_retries"] = [helper, root, dict(event="end", success=True, client="root")]
        row = self.replay()
        self.assertEqual((row["provider_retry_recovered"], row["provider_retry_exhausted"]), (1, 1))
        self.record["provider_retries"] = [helper, root]
        self.assertEqual(self.replay()["provider_retry_exhausted"], 2)

    def test_usage(self):
        agent = read(self.folder / "root/metrics.json")
        agent["messages"].append({})
        counts, partial = audit.count_tokens(agent, "pi")
        self.assertEqual(counts["total"], 10)
        self.assertTrue(partial)
        agent["usage"] = dict(input_tokens=4, cache_creation_input_tokens=0,
                              cache_read_input_tokens=3, output_tokens=5)
        counts, partial = audit.count_tokens(agent, "claude")
        self.assertEqual(counts["total"], 12)
        self.assertFalse(partial)

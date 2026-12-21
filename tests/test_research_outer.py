"""Check the outer custody boundary with no live model or daemon."""

from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from bench import run
from harness import adapters, bridge, codex, research_outer as outer
from harness.common import ROOT, dump, read
from harness.research_runtime import CONFIG, environment


class ResearchOuter(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.out = self.root / "outer"
        self.env = dict(prompt="fixture objective", tools={"codex": {"run_python": "Python"}},
                        helper_prompt="{number} {remaining} {tool_info} {public} {task}",
                        delegate_tool={"one": "helper"}, tool_info="fixture index")
        self.cfg = dict(role="outer", environment=self.env, deadline=time.monotonic() + 30,
                        docker=["docker"], name="fixture", children=1)

    def test_outer_forbids_submissions_including_helpers(self):
        with patch.object(bridge, "execute") as command:
            for child in (False, True):
                outcome = bridge.dispatch(self.root, self.cfg, {"name": "submit", "arguments": {}}, child)
                self.assertEqual(outcome["status"], "tool_error")
            command.assert_not_called()
        prompt = bridge.helper_prompt(self.root, self.cfg, "specific task", 0)
        self.assertIn("fixture index  specific task", prompt)

    def test_outer_code_path_never_reads_a_task(self):
        def simulate(args, **kwargs):
            return subprocess_run([sys.executable, *args[5:]], cwd=self.root, **kwargs)

        subprocess_run = subprocess.run
        with patch.object(bridge, "oom_kills", return_value=0), patch.object(run, "solver_input") as archive, \
                patch.object(bridge.subprocess, "run", side_effect=simulate):
            result = bridge.dispatch(self.root, self.cfg, dict(name="run_python", arguments={"code": "print(42)"}), True)
        archive.assert_not_called()
        self.assertEqual(result["stdout"], "42\n")
        self.assertFalse(list(self.root.glob("call-*/task")))

    def test_reject_bad_contract_before_spending(self):
        for adapter, billing, tools in (("pi", "subscription", {}), ("codex", "api", {}),
                                        ("codex", "subscription", {"submit": "no"})):
            model = dict(adapter=adapter, billing=billing)
            batch = dict(role="outer", models={"astra": model},
                         environment={"tools": {"codex": {"run_python": "run", **tools}}})
            with self.assertRaises(ValueError):
                outer.execute(self.out, batch, self.root, self.root / "candidate")
        self.assertFalse(self.out.exists())

    def run_fixture(self, refusal=False, timeout=False, infra=False):
        plan = read(CONFIG / "plan.json")
        batch = read(CONFIG / "batch.json")
        image = read(ROOT / plan["base_image"])
        image_id = image["daemon_ids"][0]
        profile = read(ROOT / batch["resources"])
        digest = run.digest((ROOT / batch["resources"]).read_bytes())
        research = dict(store=str(self.root), policy=plan["workspace"], system=plan["system"],
                        snapshot="parent", base=image_id, development_sha256="approved")
        batch.update(role="outer", cpusets=batch["machines"][0]["cpusets"], image=image,
                     environment=environment("outer", plan["outer_seconds"], batch["children"]),
                     duration=plan["outer_seconds"], python=sys.executable, host="fixture", cpu_model="cpu",
                     research=research, source={batch["resources"]: digest}, identity=dict(image, daemon_id=image_id))
        self.batch = batch
        dump(self.root / "batch.json", batch)
        self.enterContext(patch.object(outer.slots, "reserve"))
        self.enterContext(patch.object(outer.slots, "check_topology"))
        self.enterContext(patch.object(run, "container")).return_value.__enter__.return_value = "fixture"
        self.enterContext(patch.object(run, "checked"))
        self.enterContext(patch.object(run, "docker_endpoint", return_value="unix:///fixture"))
        self.enterContext(patch.object(run, "image_id", return_value=image_id))
        self.enterContext(patch.object(outer.driver, "archive"))
        self.enterContext(patch.object(outer.research_snapshot, "stage"))
        self.enterContext(patch.object(outer.research_snapshot, "capture", return_value="delivered",
                                       side_effect=ValueError("bad tree") if refusal else None))
        cpuset, = batch["cpusets"]
        initial = {"memory.max": str(profile["memory_mib"] * 1024**2), "memory.swap.max": "0",
                   "cpu.max": f'{profile["cpus"] * 100000} 100000', "cpuset.cpus.effective": cpuset,
                   "pids.max": str(profile["pids"]), "pids.events": {"max": 0}, "pids.peak": 1,
                   "affinity": sorted(outer.slots._cores(cpuset)), "usage_usec": 0,
                   "memory.events": {"max": 0, "oom": 0, "oom_kill": 0}}
        self.enterContext(patch.object(outer.slots, "measure", return_value=initial))

        def monitor(out, batch, record, docker, name, profile, cpuset, prompt, deadline, start):
            if infra:
                raise RuntimeError("monitor failed")
            record.update(elapsed=2, cpu_interference={"capacity_seconds": 8}, memory_events=initial["memory.events"],
                          cgroup=dict(initial, usage_usec=1000000), gpu_sampling=dict(count=1, samples=[{}]))
            cfg = read(out / "config.json")
            self.assertTrue({"case", "truth"}.isdisjoint(cfg))
            for folder, child in (("root", False), ("child-fixture", True)):
                specs = codex.tools(adapters.tools_env(cfg, out, child))
                self.assertEqual(set(specs), {"run_python"} if child else {"run_python", "delegate"})
                (out / folder).mkdir()
                (out / folder / "prompt.txt").write_text(prompt)
                usage = dict(input=3, cacheWrite=0, cacheRead=5, output=7, reasoning=4, totalTokens=15)
                spec = cfg["model"]
                dump(out / folder / "metrics.json", dict(child=child, key=cfg["key"], start=1, end=2,
                     auth="chatgpt", finish="stop", returncode=0, timeout=timeout, isolated_dynamic_tools=True,
                     requested_effort=spec["effort"], effort=spec["effort"], model=spec["model"],
                     tools=list(specs), messages=[dict(model=spec["model"], usage=usage)],
                     interface=dict(system=plan["system"], tools=specs, sources=[], provider=spec["provider"])))
            return dict(finish="stop", timeout=timeout), deadline

        self.enterContext(patch.object(outer.driver, "monitored", monitor))
        return outer.execute(self.out, batch, self.root / "approved", self.root / "candidate")

    def test_replay_counts_helpers_and_detects_modified_prompts(self):
        row = self.run_fixture()
        self.assertEqual((row["total"], row["reasoning"], row["cpu_seconds"]), (30, 8, 1))
        self.assertEqual(row["candidate_sha256"], "delivered")
        (self.out / "child-fixture/prompt.txt").write_text("changed")
        with self.assertRaisesRegex(ValueError, "hash mismatch"):
            outer.audit(self.out, self.batch)

    def test_refused_artifact_preserves_costs(self):
        row = self.run_fixture(refusal=True)
        self.assertIsNone(row["candidate_sha256"])
        self.assertEqual(row["delivery_error"], "bad tree")
        self.assertEqual(row["total"], 30)

    def test_timeout_still_delivers_but_partial_usage_is_labeled(self):
        row = self.run_fixture(timeout=True)
        self.assertEqual((row["stop"], row["token_status"]), ("timeout", "lower_bound"))
        self.assertEqual(row["candidate_sha256"], "delivered")

    def test_monitor_failure_preserves_infra_report(self):
        with self.assertRaisesRegex(RuntimeError, "monitor failed"):
            self.run_fixture(infra=True)
        self.assertEqual(read(self.out / "run.json")["stop_class"], "infrastructure_error")
        self.assertFalse((self.root / "candidate").exists())

    def test_quiescence_rejects_host_or_wrong_init_and_uses_only_private_pids(self):
        self.enterContext(patch.object(sys, "argv", ["", "host", "expected"]))
        namespace = self.enterContext(patch("os.readlink", return_value="host"))
        init = self.enterContext(patch.object(Path, "read_bytes", return_value=b"other"))
        self.enterContext(patch("os.getpid", return_value=7))
        listing = self.enterContext(patch("os.listdir", side_effect=[["1", "7", "9"], ["1", "7"]]))
        pidfd = self.enterContext(patch("os.pidfd_open", return_value=19))
        stop = self.enterContext(patch("signal.pidfd_send_signal"))
        self.enterContext(patch("select.poll")).return_value.poll.return_value = [(19, 1)]
        with self.assertRaises(RuntimeError):
            exec(outer._QUIESCE, {})
        namespace.return_value = "session"
        with self.assertRaises(RuntimeError):
            exec(outer._QUIESCE, {})
        listing.assert_not_called()
        init.return_value = b"python3\0-c\0expected\0"
        exec(outer._QUIESCE, {})
        pidfd.assert_called_once_with(9)
        stop.assert_called_once()

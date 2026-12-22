"""Model-free replay of the controller. No access to host credentials or real tasks."""

from contextlib import nullcontext
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from harness import adapters, codex, research as r, research_finish as finish
from harness.common import assignments, dump, fingerprint, load_config, read
from harness.research_runtime import CONFIG, check_inner, digest


class Study(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.enterContext(patch.object(r, "PRIVATE", base))
        self.enterContext(patch.dict(os.environ, AIG_HOST_1="fixture"))
        self.enterContext(patch("harness.common.socket.gethostname", return_value="fixture"))
        self.root = base / "private"
        plan = read(CONFIG / "plan.json")
        plan.update(development_cases=1, heldout_cases=1, heldout_families=1)
        self.enterContext(patch.object(r, "read", side_effect=lambda p: plan if p == CONFIG / "plan.json" else read(p)))
        self.enterContext(patch.object(r.slots, "check_topology"))
        self.enterContext(patch.object(r.slots, "gpu_status", return_value={}))
        self.enterContext(patch.object(r.slots, "batch_lock", return_value=nullcontext()))
        self.enterContext(patch.object(r.slots, "reserve", return_value=nullcontext()))
        self.enterContext(patch.object(r.preflight, "check_interpreter"))
        self.enterContext(patch.object(r, "pinned", side_effect=lambda cfg: dict(
            revision="fixture", source=fingerprint(r.BATCH, cfg), codex="fixture")))
        self.enterContext(patch.object(r.preflight.subprocess, "check_output",
                                      side_effect=lambda a, **kw: "" if "status" in a else "fixture"))
        self.enterContext(patch.object(r.run, "docker_endpoint", return_value="fixture"))
        self.enterContext(patch.object(r.preflight, "check_image", return_value={}))
        self.enterContext(patch.object(r.research_probe, "check", side_effect=lambda path, b, p:
                                      dict(snapshot=b["research"]["snapshot"])))
        self.enterContext(patch.object(os, "sched_getaffinity", return_value=set(range(16, 20))))
        cfg = read(r.BATCH)
        image = read(r.ROOT / plan["base_image"])
        actual = dict(image, daemon_id=image["daemon_ids"][0])
        self.enterContext(patch.object(r.identity, "verify_image", return_value=actual))
        dump(base / "image.json", dict(id=actual["daemon_id"]))
        (base / "truth").mkdir()
        selection = dict(sampling="test", exposure=dict(cases=[], families=[], truths=[]), cases=[])
        for key, formula, truth, split in [("public01", "x", "10", "development"),
                                             ("secret02", "1 - x", "01", "heldout")]:
            path = base / "inputs/cases" / key
            path.mkdir(parents=True)
            (path / "task.txt").write_text("One input bit, one output bit")
            (path / "function.py").write_text(f"def f(x): return {formula}")
            dump(path / "case.json", dict(inputs=1, outputs=1, depth=cfg["depth"]))
            (base / "truth" / f"{key}.truth").write_text(truth)
            selection["cases"].append(dict(id=key, family=key + "family", split=split, reference=2))
        dump(base / "manifest.json", r.data.build_manifest(base, selection, cfg["depth"]))
        self.enterContext(patch.object(r.run, "preflight"))
        self.enterContext(patch.object(r.codex_quota, "record", side_effect=self.quota))
        r.register(self.root, base / "manifest.json", base / "image.json", "operator")
        self.enterContext(patch.object(r.dispatcher, "dispatch", side_effect=self.dispatch))
        self.enterContext(patch.object(r.audit, "audit", side_effect=self.replay))
        self.enterContext(patch.object(r.audit, "export", side_effect=self.export))
        self.enterContext(patch.object(r.outer, "execute", side_effect=self.execute))
        self.enterContext(patch.object(r.outer, "audit", side_effect=lambda out, b: read(out / "run.json")))

    @staticmethod
    def quota(folder, batch):
        with (folder / "codex-quota.jsonl").open("a") as f:
            print(json.dumps(dict(primary=dict(resetsAt=1, usedPercent=5), allowed=True,
                                  subscription_stop_percent=batch["subscription_stop_percent"])), file=f)
        return True

    def dispatch(self, path, batch, truth, done):
        self.quota(path, batch)
        self.assertEqual(batch["role"], "inner")
        self.assertEqual(set(batch["smoke"]["first"]), {"astra"})
        work = assignments(batch)
        for name, (_, key) in work.items():
            folder = path / name
            shutil.copytree(path / "cases" / key / "task", folder / "task")
            shutil.copy(CONFIG / "resources.txt", folder / "resources.txt")
            dump(folder / "run.json", dict(case_name=key, calls=[], stop_class="auto", infrastructure_errors=[],
                cgroup_start=dict(usage_usec=0), cgroup=dict(usage_usec=5), truth_sha256=r.sha(truth / (key+".truth")),
                batch_sha256=r.sha(path / "batch.json")))
        dump(path / "progress.json", dict(done={k: "auto" for k in work}))

    @staticmethod
    def replay(folder, truth):
        batch = read(folder / "batch.json")
        check_inner(folder, batch)
        return [dict(label=name, case=key, state="verified", passed=True, ands=2, task_sha256=key,
                     token_status="complete", total=5, reasoning=1, seconds=4)
                for name, (_, key) in assignments(batch).items()]

    @staticmethod
    def export(folder, rows):
        dump(folder / "usage.json", rows)
        return 0

    def execute(self, out, batch, dev, candidate):
        self.assertEqual(len(list(dev.iterdir())), 1)
        self.assertNotIn("secret02", str(read(out.parent / "exposure.json")))
        out.mkdir()
        shutil.copytree(CONFIG / "start", candidate)
        (candidate / "AGENTS.md").write_text("New local documentation.")
        row = dict(candidate_sha256=r.trees.content_hash(candidate, batch["research"]["policy"]),
                   seconds=6, cpu_seconds=2, total=10, reasoning=2, token_status="complete")
        dump(out / "run.json", row)
        return row

    def advance(self):
        r.prepare(self.root, *r.validate(self.root))
        self.assertIsNone(r.step(self.root, *r.validate(self.root)[:3]))

    def decision(self, human=False):
        reg, h, *_ = r.validate(self.root)
        decision = dict(action="approve", human_solution=human, human_seconds=12,
                        reviewer="reviewer", rationale="tested", isolated=True, reproducible=True,
                        correct=True, no_leakage=True, candidate_sha256=h["stages"][-1]["delivery"])
        return reg, h, decision


    def test_complete_locked_replay(self):
        for _ in range(3):
            self.advance()
        reg, h, decision = self.decision()
        with self.assertRaises(ValueError):
            r.lock(self.root, reg, h, {})
        r.review(self.root, reg, h, decision)
        self.assertEqual(len(h["snapshots"]), 2)
        with self.assertRaises(ValueError):
            r.lock(self.root, reg, h, {})
        self.advance()
        self.advance()
        reg, h, cfg, _ = r.validate(self.root)
        r.lock(self.root, reg, h, {})
        result = r.report(self.root, reg, h, cfg)
        self.assertEqual(result["primary"]["overall"]["coverage"]["both"], 1)
        self.assertEqual(result["costs"]["by_role"]["outer"]["human_seconds"], 12)
        self.assertEqual(result, r.report(self.root, reg, h, cfg))
        h["reviews"][0]["human_solution"] = True
        with self.assertRaises(ValueError):
            r.report(self.root, reg, h, cfg)

    def test_human_solution_is_not_primary(self):
        for _ in range(3):
            self.advance()
        r.review(self.root, *self.decision(True))
        self.advance()
        self.advance()
        self.assertIsNone(r.selection(*r.validate(self.root)[:2]))

    def test_rejection_stops_without_new_snapshot(self):
        for _ in range(3):
            self.advance()
        reg, h, decision = self.decision()
        decision["action"] = "reject"
        r.review(self.root, reg, h, decision)
        self.assertIsNone(r.selection(reg, h))
        self.assertEqual(h["snapshots"], [reg["start"]])

    def test_terminal_outer_infrastructure_incident_preserves_budget(self):
        self.advance()
        self.advance()
        r.prepare(self.root, *r.validate(self.root))
        reg, h, cfg, _ = r.validate(self.root)
        folder = self.root / "v0-outer"
        (folder / "run").mkdir()
        self.quota(folder, cfg)
        with self.assertRaises(ValueError):
            r.step(self.root, reg, h, cfg)
        dump(folder / "run/run.json", dict(stop_class="auto"))
        with self.assertRaises(ValueError):
            r.close_failed_outer(self.root, reg, h, cfg, "fixture")
        dump(folder / "run/run.json", dict(stop_class="infrastructure_error",
                                           infrastructure_errors=["fixture"], elapsed=5))
        r.close_failed_outer(self.root, reg, h, cfg, "fixture")
        r.lock(self.root, reg, h, {})
        result = r.report(self.root, reg, h, cfg)
        self.assertIsNone(result["primary"])
        self.assertEqual(len(result["heldout"][reg["start"]]), 1)
        cost = result["costs"]["by_role"]["outer"]
        self.assertEqual(cost["budget_seconds"], reg["outer_budget"])
        self.assertEqual(cost["seconds"], 5)
        self.assertIsNone(cost["total_tokens"])

    def test_outer_recovery_replays_instead_of_spending_twice(self):
        self.advance()
        self.advance()
        r.prepare(self.root, *r.validate(self.root))
        reg, h, cfg, _ = r.validate(self.root)
        folder = self.root / "v0-outer"
        self.quota(folder, cfg)
        row = self.execute(folder / "run", read(folder / "batch.json"),
                           folder / "development", folder / "candidate")
        dump(folder / "run/run.json", dict(row, stop_class="auto"))
        r.step(self.root, reg, h, cfg)
        r.outer.execute.assert_not_called()
        self.assertIsNone(h["stages"][-1]["cost"]["subscription_points"])

    def test_register_recovers_after_failed_admission(self):
        base = self.root.parent
        args = r.argparse.Namespace(action="register", root=base / "new", custodian="operator",
                                    manifest=base / "manifest.json", image_manifest=base / "image.json")
        with patch.object(r.data, "reserve"), patch.object(r.identity, "verify_image", side_effect=ValueError):
            with self.assertRaises(ValueError):
                r.command(args)
        self.assertFalse(args.root.exists())
        with patch.object(r.data, "reserve"):
            r.command(args)
            r.validate(args.root)
            with self.assertRaises(ValueError):
                r.command(args)

    def test_quota_pause_never_audits_partial_work(self):
        r.prepare(self.root, *r.validate(self.root))
        with patch.object(r.dispatcher, "dispatch", return_value="quota_review"):
            self.assertEqual(r.step(self.root, *r.validate(self.root)[:3]), os.EX_TEMPFAIL)
        r.audit.audit.assert_not_called()
        self.assertFalse(read(self.root / "history.json")["stages"])

    def test_reject_preflight_and_prompt_drift(self):
        with self.assertRaises(ValueError):
            r.step(self.root, *r.validate(self.root)[:3])
        r.prepare(self.root, *r.validate(self.root))
        path = self.root / "v0-development-0/batch.json"
        b = read(path)
        b["research"]["system"] = "unregistered"
        dump(path, b)
        with self.assertRaises(ValueError):
            r.step(self.root, *r.validate(self.root)[:3])

    def test_new_line_is_subscription_only_and_never_auto_loads_docs(self):
        with self.assertRaises(ValueError):
            load_config(r.BATCH)
        reg, h, cfg, _ = r.validate(self.root)
        m = cfg["models"]["astra"]
        self.assertEqual((m["model"], m["effort"], m["billing"]), ("gpt-6.3-astra", "medium", "subscription"))
        for role in ("inner", "outer"):
            for child in (True, False):
                b = dict(cfg, model=m, role=role, environment=r.environment(role, cfg["duration"], cfg["children"]))
                tools = codex.tools(adapters.tools_env(b, self.root, child))
                self.assertEqual(set(tools), set(adapters.tool_names(b, child)))
                self.assertNotIn("AGENTS.md", json.dumps(b["environment"]))
                self.assertNotIn("secret02", json.dumps(tools))

    def register_stream(self):
        base = self.root.parent
        self.root = base / "stream"
        plan = r.study_plan(True)
        selection = dict(sampling="fixture", exposure=dict(cases=[], families=[], truths=[]), cases=[])
        n = plan["development_cases"]
        for i in range(n + plan["heldout_cases"]):
            key = f"fixture_{i:04d}"
            folder = base / "inputs/cases" / key
            folder.mkdir()
            (folder / "task.txt").write_text("Three bits in, one bit out")
            (folder / "function.py").write_text(f"def f(x): return ({i} >> x) & 1")
            dump(folder / "case.json", dict(inputs=3, outputs=1, depth=read(r.BATCH)["depth"]))
            (base / "truth" / f"{key}.truth").write_text(f"{i:08b}")
            selection["cases"].append(dict(id=key, family="dev" if i < n else key,
                                           split="development" if i < n else "heldout", reference=1))
        manifest = base / "stream.json"
        dump(manifest, r.data.build_manifest(base, selection, read(r.BATCH)["depth"]))
        r.register(self.root, manifest, base / "image.json", "operator", stream=True)

    def test_stream_budget_and_exposure(self):
        plan = r.study_plan(True)
        cfg = plan["stream"]
        with self.assertRaisesRegex(ValueError, "stream size"):
            r.research_stream.configure(plan, {}, read(r.BATCH)["duration"])
        with self.assertRaisesRegex(ValueError, "incomplete stream panel"):
            r.research_stream.comparisons([dict(stage=dict(split="heldout", panel="r0", arm="origin"))], {}, set())
        with self.assertRaisesRegex(ValueError, "budget"):
            r.research_stream.configure(plan, dict(cfg, max_slot_seconds=1), read(r.BATCH)["duration"])
        with self.assertRaisesRegex(ValueError, "previously exposed"):
            r.research_stream.partitions(dict(development={"a": dict(exposure="known")}, heldout={}),
                                         dict(plan, development_cases=1, heldout_cases=0))

    def test_stream_replay(self):
        self.register_stream()
        reg, h, *_ = r.validate(self.root)
        plan = reg["plan"]
        self.assertLessEqual(reg["inner_budget"] + reg["outer_budget"], plan["stream"]["max_slot_seconds"])
        seen = []
        for i, block in enumerate(reg["panels"]["rounds"]):
            self.advance()
            seen += block["development"]
            r.prepare(self.root, *r.validate(self.root))
            folder = self.root / f"r{i}-outer"
            exposed = read(folder / "exposure.json")
            self.assertEqual([v["case"] for v in exposed.values()], seen)
            self.assertEqual(len(set(seen)), len(seen))
            with patch.object(r.outer, "execute", side_effect=self.stream_proposal):
                r.step(self.root, *r.validate(self.root)[:3])
            reg, h, decision = self.decision()
            if i == 0:
                decision["action"] = "reject"
            r.review(self.root, reg, h, decision)
            with self.assertRaisesRegex(ValueError, "outstanding review"):
                r.review(self.root, reg, h, decision)
            if i:
                self.advance()
                self.advance()
        self.advance()
        with self.assertRaisesRegex(ValueError, "incomplete"):
            r.lock(self.root, *r.validate(self.root)[:2], {})
        self.advance()
        reg, h, cfg, _ = r.validate(self.root)
        r.lock(self.root, reg, h, {})
        result = r.report(self.root, reg, h, cfg)
        self.assertEqual(result, r.report(self.root, reg, h, cfg))
        self.assertEqual(set(result["evaluations"]), {"r1", "r2"})
        self.assertEqual({p["case"] for p in result["primary"]["points"]}, set(reg["panels"]["final"]))
        self.assertEqual(result["primary"]["right"], h["snapshots"][-1])
        for i in (1, 2):
            panel = result["evaluations"][f"r{i}"]
            self.assertEqual({p["case"] for p in panel["points"]}, set(reg["panels"]["rounds"][i]["evaluation"]))
            self.assertEqual(panel["left"], reg["start"])
            self.assertFalse(panel["unpaired"])

    @staticmethod
    def stream_proposal(out, batch, dev, candidate):
        out.mkdir()
        shutil.copytree(CONFIG / "start", candidate)
        (candidate / "AGENTS.md").write_text("Local documentation " + str(len(list(dev.iterdir()))))
        row = dict(candidate_sha256=r.trees.content_hash(candidate, batch["research"]["policy"]),
                   seconds=6, cpu_seconds=2, total=10, reasoning=2, token_status="complete")
        dump(out / "run.json", row)
        return row

    def test_generated_stream_only_materializes_current_panel(self):
        self.generated_stream(False)

    def test_finish_only_remaining_frozen_pairs(self):
        self.generated_stream(True)

    def generated_stream(self, extend):
        base = self.root.parent
        self.root = base / "generated"
        exposure = base / "exposure.json"
        dump(exposure, dict(cases=[], families=[], truths=[]))
        r.command(r.argparse.Namespace(action="generate", root=self.root, exposure=exposure,
                                       image_manifest=base / "image.json"))
        reg, h, *_ = r.validate(self.root)
        self.assertFalse((self.root / "draws").exists())
        self.assertFalse(set(reg["generator"]["development"]) & set(reg["generator"]["heldout"]))
        self.assertFalse(set(reg["generator"]["heldout"]) & set(reg["generator"]["settings"]["development_only"]))

        def synth(folder, task, rtl, *args):
            env = {}
            exec(task["function.py"], env)
            spec = json.loads(task["case.json"])
            values = [env["f"](x) for x in range(1 << spec["inputs"])]
            truth = b"\n".join(bytes(48 + ((v >> i) & 1) for v in reversed(values))
                               for i in range(spec["outputs"]))
            return truth, b"test fixture", dict(ands=2, depth=2)

        with patch.object(r.run, "local_docker", return_value=([], [])), \
             patch.object(r.generator, "synthesize", side_effect=synth) as synthesis, \
             patch.object(r.outer, "execute", side_effect=self.stream_proposal):
            self.advance()
            reg, h, *_ = r.validate(self.root)
            dev = reg["index"]["development"]
            self.assertEqual(len({x["family"] for x in dev.values()}), len(dev))
            self.assertFalse(reg["index"]["heldout"])
            self.advance()
            reg, h, decision = self.decision()
            decision["reviewer"] = reg["custodian"]
            r.review(self.root, reg, h, decision)
            self.assertFalse(reg["index"]["heldout"])
            self.advance()
            count = synthesis.call_count
            self.advance()
            self.assertEqual(synthesis.call_count, count)
            reg, h, *_ = r.validate(self.root)
            self.assertEqual(len(reg["index"]["heldout"]), reg["plan"]["stream"]["evaluation_per_round"])
            self.assertFalse(set(reg["panels"]["final"]) & reg["index"]["heldout"].keys())
            self.advance()
            self.advance()
            revealed = read(self.root / "r1-outer/exposure.json")
            self.assertFalse({v["case"] for v in revealed.values()} & reg["index"]["heldout"].keys())
            if extend:
                reg, h, decision = self.decision()
                decision["action"] = "reject"
                r.review(self.root, reg, h, decision)
                self.advance()
                self.advance()
                self.advance()
                self.advance()
                r.review(self.root, *self.decision())
                self.finish_pairs()
                return
            record = next((self.root / "draws").glob("*/draw.json"))
            dump(record, {})
            with self.assertRaisesRegex(ValueError, "changed problem draw"):
                r.validate(self.root)

    def finish_pairs(self):
        args = r.argparse.Namespace(start="r2-origin", stage="r2-origin", runs=10,
                                   stop_percent=33, reason="operator approval")
        initial = read(self.root / "registration.json")
        for name in ("r2-origin", "r2-current", "final-current", "final-origin"):
            args.stage = name
            r.prepare(self.root, *r.validate(self.root))
            folder = self.root / name
            batch = read(folder / "batch.json")
            with self.assertRaises(ValueError):
                finish.finish(self.root, r.argparse.Namespace(**dict(vars(args), runs=11)), "admin")
            self.assertFalse((folder / "subscription-extension.json").exists())
            if name == args.start:
                with patch.object(r.dispatcher, "dispatch", return_value="quota_review") as gate:
                    self.assertEqual(finish.finish(self.root, args, "admin"), os.EX_TEMPFAIL)
                    self.assertEqual(gate.call_args.args[1]["subscription_stop_percent"], 33)
                self.assertFalse((folder / "usage.json").exists())
            with self.assertRaises(ValueError):
                finish.finish(self.root, args, "changed")
            self.assertIsNone(finish.finish(self.root, args, "admin"))
            self.assertEqual(read(folder / "batch.json"), batch)
            self.assertEqual(read(folder / "subscription-extension.json"),
                             read(self.root / "history.json")["stages"][-1]["extension"])
            with self.assertRaises(ValueError):
                finish.finish(self.root, args, "admin")
        self.assertEqual(read(self.root / "registration.json"), initial)
        reg, h, cfg, _ = r.validate(self.root)
        args.stage = None
        args.lock = self.root / "disclosures.json"
        dump(args.lock, {})
        receipt = folder / "subscription-extension.json"
        original = read(receipt)
        dump(receipt, {})
        with self.assertRaisesRegex(ValueError, "receipt"):
            finish.finish(self.root, args, "admin")
        dump(receipt, original)
        with self.assertRaisesRegex(ValueError, "thresholds"):
            finish.check_log(folder, 30)
        finish.finish(self.root, args, "admin")
        args.report, args.lock = True, None
        finish.finish(self.root, args, "admin")
        result = read(self.root / "results.json")
        finish.finish(self.root, args, "admin")
        self.assertEqual(result, read(self.root / "results.json"))
        self.assertEqual(read(self.root / "subscription-groups.json")["panels"],
                         dict(r0=30, r1=30, r2=33, final=33))
        self.assertEqual(set(result["evaluations"]), {"r0", "r1", "r2"})

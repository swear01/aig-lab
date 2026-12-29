"""The Freehand runner, without a model or container."""

import base64
import io
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
import unittest.mock

from agentq import agents
from agentq.freehand import kit, run, tools, untried
from harness import front_score
from harness.baseline import settings
from harness.baseline_batch import table

ROOT = Path(__file__).resolve().parents[1]
CFG = run.load(ROOT / "configs/agentq/freehand.json")
EXTENDED = run.load(ROOT / "configs/agentq/freehand-extended.json")
CASE = dict(inputs=2, outputs=1, depth=64)
TRUTH = b"1000\n"  # AND of two inputs, highest input first.
AND = b"aag 3 2 0 1 1\n2\n4\n6\n6 4 2\n"
OR = b"aag 3 2 0 1 1\n2\n4\n7\n6 5 3\n"


class Broker:
    """Runs jobs as plain local processes."""

    timeout = 60

    def __init__(self):
        self.calls, self.state = [], dict(cpu_seconds=10.0, solve_seconds=5.0)

    def call(self, method, path, **body):
        self.calls.append((path, body))
        if path.startswith("/tasks/") and method == "GET":
            return dict(self.state)
        return dict(id=1, task="t", state="done", reason=None, exit=0, output="hi", truncated=False)

    def run(self, task, key, argv):
        out = subprocess.run([sys.executable, *argv[1:]] if argv[0] == "python3" else argv, capture_output=True, text=True)
        return dict(state="done", reason=None, exit=out.returncode, output=out.stdout + out.stderr)


class Folder(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.out, self.broker = Path(temp.name), Broker()

    def budget(self, stop=None, compute=False):
        (self.out / "budget.json").write_text(json.dumps(dict(spent={}, stop=stop, compute=compute)))


class KitTests(unittest.TestCase):
    def test_the_kit_names_no_benchmark_or_result(self):
        found, builds = kit.files(**EXTENDED["search"])
        text = b"\n".join(found.values()).decode()
        for name in CFG["cases"] | EXTENDED["cases"]:
            self.assertNotIn(name, text)
        for word in ("IWLS", "virtual best", "issue"):
            self.assertNotIn(word, text)
        self.assertFalse({"purpose", "cases", "seeds"} & json.loads(found["search.json"]).keys())
        self.assertEqual(builds.keys(), {"native.so", "shallow"})
        self.assertTrue(all("-O3" in args and args[-1] in found for args in builds.values()))
        self.assertFalse([name for name in found if name.endswith((".aig", ".v", ".md"))])
        self.assertLess(len(kit.pack(dict(kit=found))), 128 << 10)  # The limit of one argument.

    def test_a_batch_without_a_search_program_differs_only_in_that(self):
        with_kit, without = EXTENDED, run.load(ROOT / "configs/agentq/freehand-no-kit.json")
        paragraphs = [text for text in with_kit["prompt"].split("\n\n") if not text.startswith("/kit/search.py")]
        self.assertEqual(without["prompt"], "\n\n".join(paragraphs))
        for name in ("prompt", "isolation_prompt"):
            self.assertNotIn("/kit", without[name])
        for name in ("system_prompt", "effort", "image", "tools", "budget", "seeds", "profiles", "auto_compact_tokens"):
            self.assertEqual(without[name], with_kit[name], name)
        clean = run.load(ROOT / "configs/agentq/freehand-clean.json")
        self.assertEqual({name for name in without if clean[name] != without[name]}, {"purpose", "prompt", "image"})
        self.assertEqual(clean["prompt"], re.sub(r"There are python3, g\+\+.*\(compile with lsils-cxx\)", "There are python3 and g++", without["prompt"]))
        self.assertEqual(len(clean["cases"]), 57)
        host, bare = (json.loads((ROOT / f"configs/agentq/freehand-host{name}.json").read_text()) for name in ("", "-no-kit"))
        self.assertEqual(host["container"]["tmpfs_mib"].pop("/kit"), 64)
        del bare["images"]["clean"]
        self.assertEqual(host | dict(purpose=""), bare | dict(purpose=""))
        with tempfile.TemporaryDirectory() as temp:
            fleet = run.Freehand(without, "socket", Path(temp), "p", [("t01", "u01", 101)], None, 4096)
            fleet.client = unittest.mock.Mock()
            fleet.client.run.return_value = dict(state="done", exit=0)
            fleet.cfg["cases"]["u01"] = "data/baseline/ex259"
            fleet.prepare(*fleet.pick(0))
            (_, _, argv), = (call.args for call in fleet.client.run.call_args_list)
            with tarfile.open(fileobj=io.BytesIO(base64.b64decode(argv[-1])), mode="r:xz") as tar:
                self.assertEqual(sorted(tar.getnames()), ["task/case.json", "task/function.py"])

    def test_the_kit_holds_every_module_that_it_imports(self):
        found, _ = kit.files(**EXTENDED["search"])
        for name in ("harness/relay_shallow.py", "harness/relay_guest.py", "harness/relay_native.py", "harness/relay_escape.py"):
            text = found[name].decode()
            together = ", ".join(re.findall(r"^from harness import (.+)", text, re.M))
            for module in re.findall(r"^from harness\.(\w+) import", text, re.M) + re.findall(r"\w+", together):
                if module != "containers":  # search.py stands in for it.
                    self.assertIn(f"harness/{module}.py", found)

    def test_the_kit_refuses_a_stage_that_it_cannot_run(self):
        with self.assertRaisesRegex(ValueError, "cpu stage"):
            kit.files(**CFG["search"] | {"settings": "configs/baseline/relay/screen-cpu.json"})

    def test_the_start_settings_of_a_batch_stay_out_of_the_kit(self):
        own = json.loads((ROOT / EXTENDED["search"]["settings"]).read_text())
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "settings.json"
            path.write_text(json.dumps(own | {"templates": "configs/baseline/function-long.json"}))
            found, _ = kit.files(**EXTENDED["search"] | {"settings": str(path)})
        self.assertNotIn("templates", json.loads(found["search.json"]))

    def test_only_settings_with_the_shallow_engine_add_it(self):
        first, second = (kit.files(**cfg["search"])[0] for cfg in (CFG, EXTENDED))
        self.assertEqual(second.keys() - first.keys(), {"harness/relay_shallow.py", "harness/relay_shallow.cpp", "harness/relay_engine.py"})
        self.assertIn("shallow", json.loads(second["search.json"]))
        self.assertNotIn("shallow", json.loads(first["search.json"]))

    def test_the_kit_searches_as_method_a_does(self):
        """With the budget and jobs of method A, the kit enters the same module with the same settings, seed and depth."""
        path = ROOT / "configs/baseline/relay/extended-1800.json"
        own = json.loads(path.read_text())  # As harness/relay_batch.py completes it.
        own["short_flows"] = settings(ROOT / own["short"])["flows"]
        own["extra_flows"] = [flow for flow in settings(ROOT / own["long"])["flows"] if flow not in own["short_flows"]]
        found, _ = kit.files(**EXTENDED["search"])
        for name in found.keys() & {str(file.relative_to(ROOT)) for file in (ROOT / "harness").glob("relay_*")}:
            self.assertEqual(found[name], (ROOT / name).read_bytes())
        with tempfile.TemporaryDirectory() as temp:
            for name, data in found.items():
                file = Path(temp, "kit", name)
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(data)
            (Path(temp) / "case.json").write_text(json.dumps(CASE))
            (Path(temp) / "check.py").write_text("""
import json, pathlib, runpy, sys, types
kit, task = pathlib.Path("kit").resolve(), pathlib.Path(".").resolve()
sys.path.insert(0, str(kit))
sys.modules["harness.containers"] = types.SimpleNamespace(cpu=None, read=None)
from harness import relay_shallow
def run(cfg, mode, seed, starts, depth, work):
    print(json.dumps(dict(cfg=cfg | dict(wall_seconds=None), mode=mode, seed=seed, depth=depth,
                          module=relay_shallow.__file__, engine=str(relay_shallow.ENGINE))))
    sys.exit()
relay_shallow.run = run
source = (kit / "search.py").read_text().replace('Path("/task")', f'Path({str(task)!r})')
exec(compile(source, str(kit / "search.py"), "exec"), dict(__name__="__main__", __file__=str(kit / "search.py")))
""")
            out = subprocess.run([sys.executable, "-B", "check.py", "--out", "out", "--seconds", str(own["cpu_seconds"]), "--jobs", str(own["jobs"]),
                                  "--seed", "101", "--start", "x.aig", "--only-start"], cwd=temp, capture_output=True, text=True)
            self.assertEqual(out.returncode, 0, out.stderr)
            seen = json.loads(out.stdout)
            self.assertEqual((seen["seed"], seen["depth"], seen["mode"]), (101, CASE["depth"], own["profiles"][0]))
            self.assertEqual((seen["module"], seen["engine"]), tuple(str(Path(temp).resolve() / "kit" / name) for name in ("harness/relay_shallow.py", "shallow")))
        batch = {"purpose", "cases", "seeds", "profiles", "cpu", "short", "long", "wall_seconds"}
        self.assertEqual({name: value for name, value in seen["cfg"].items() if name not in ("mode", "wall_seconds")},
                         {name: value for name, value in own.items() if name not in batch})

    def test_every_case_is_neutral(self):
        self.assertEqual(len(CFG["cases"]), 15)
        for name, folder in CFG["cases"].items():
            case, files = kit.case(ROOT / folder)
            self.assertEqual(set(files), {"case.json", "function.py"})
            text = CFG["prompt"].format(**case, function=files["function.py"].decode(), cpu_seconds=1)
            self.assertNotRegex(text, rf"{name}|IWLS|ref\.v")

    def test_a_leak_is_refused(self):
        with unittest.mock.patch.object(kit, "SOURCES", ("docs/protocol.md",)), self.assertRaises((ValueError, KeyError)):
            kit.files(**CFG["search"])


class UntriedTests(Folder):
    def test_cases_refused_at_once_are_not_tried_again(self):
        names = {"a": [(2, 2), (2, 2)], "b": [(2, 2), (2, 3)], "c": [(2, 2)], "d": [(0, 5), (2, 2)]}
        seeds = [1, 2, 3, 4]
        run.dump(self.out / "batch.json", dict(config=dict(profiles=["freehand"], seeds=seeds, cases=dict.fromkeys(names, "x"))))
        for name, runs in names.items():
            for seed, (refusals, requests) in zip(seeds, runs):
                folder = self.out / name / f"freehand-{seed}"
                folder.mkdir(parents=True)
                run.dump(folder / "run.json", dict(refused=bool(refusals), refusals=refusals, spent=dict(requests=requests)))
        (self.out / "a/freehand-3").mkdir()
        run.dump(self.out / "a/freehand-3/run.json", dict(kept=True, refused=True))
        with unittest.mock.patch("sys.argv", ["untried", "--batch", str(self.out), "--after", "2"]), unittest.mock.patch("builtins.print"):
            untried.main()
        self.assertEqual([path.parent.parent.name for path in self.out.glob("*/freehand-4/run.json")], ["a"])
        self.assertIn("kept", run.read(self.out / "a/freehand-3/run.json"))
        self.assertTrue(run.settled(self.out / "a/freehand-4"))
        self.assertEqual(run.refused(self.out), (dict.fromkeys("abcd", "x"), False))
        record = run.read(self.out / "a/freehand-4/run.json")
        shutil.rmtree(self.out / "a")
        run.dump(self.out / "a.json", record)
        folder = self.out / "a/freehand-4"
        folder.mkdir(parents=True)
        run.dump(folder / "run.json", record)
        cfg = dict(cases={"a": "x"}, seeds=[4], profiles=["freehand"])
        run.dump(self.out / "batch.json", dict(config=cfg))
        self.assertEqual(front_score.load(self.out), {"a": {4: []}})
        for name in "bcd":
            shutil.rmtree(self.out / name)
        self.assertEqual(run.totals(self.out, cfg)["complete"], 1)


class ToolTests(Folder):
    def setUp(self):
        super().setUp()
        (self.out / "truth").write_bytes(TRUTH)
        (self.out / "circuits").mkdir()
        self.budget()
        self.session = tools.Tools(self.broker, "t", CFG["tools"], 0, self.out, CASE, 16, 5)

    def text(self, name, **args):
        return self.session.handle("tools/call", dict(name=name, arguments=args))["content"][0]["text"]

    def test_submissions_are_verified_and_kept(self):
        (self.out / "a.aag").write_bytes(AND)
        (self.out / "b.aag").write_bytes(OR)
        (self.out / "c.aag").write_bytes(b"junk")
        text = self.text("submit", paths=[f"{self.out}/*.aag"])
        self.assertIn("a.aag: correct, 1 ANDs, depth 1\n", text)
        self.assertIn("b.aag: wrong output for x = 1\n", text)
        self.assertIn("c.aag: not accepted", text)
        self.assertTrue(text.endswith("depth 1: 1"))
        self.assertEqual([path.read_bytes() for path in (self.out / "circuits").iterdir()], [AND])
        self.assertEqual(len((self.out / "submissions.jsonl").read_text().splitlines()), 3)
        self.assertIn("No such file", self.text("submit", paths=["/missing.aig"]))
        self.assertIn("must be a list", self.text("submit", paths=[1]))

    def test_limits_are_told_once(self):
        self.budget(compute=True)
        texts = [self.text("shell", command="ls", cpus=4) for _ in range(2)]
        self.assertEqual([CFG["tools"]["compute"] in text for text in texts], [True, False])
        jobs = [body for path, body in self.broker.calls if path.endswith("/jobs")]
        self.assertEqual((jobs[1]["argv"][2], "cpus" in jobs[1]), ("ulimit -t 5\nls", False))
        self.budget(stop="requests", compute=True)
        texts = [self.text("shell", command="ls") for _ in range(CFG["tools"]["grace_calls"] + 2)]
        self.assertEqual([CFG["tools"]["wrap_up"] in text for text in texts], [True] + [False] * (len(texts) - 1))
        self.assertEqual([text == CFG["tools"]["closed"] for text in texts], [False] * (len(texts) - 1) + [True])

    def test_a_held_call_returns_at_the_limit(self):
        self.session.hold = 60
        self.budget(stop="solve_seconds")
        with unittest.mock.patch.object(self.broker, "call", lambda *_, **__: dict(id=1, task="t", state="running")):
            start = time.monotonic()
            text = self.text("wait", job=1)
        self.assertLess(time.monotonic() - start, 5)
        self.assertIn(CFG["tools"]["wrap_up"], text)

    def test_front_keeps_only_useful_points(self):
        self.assertEqual(tools.front([(5, 9), (3, 12), (4, 12), (7, 8), (70, 1), (5, 10)], 64), [(3, 12), (5, 9), (7, 8)])


class RunTests(Folder):
    def setUp(self):
        super().setUp()
        self.cfg = CFG | dict(watch_seconds=0.02)
        self.fleet = run.Freehand(self.cfg, "/nowhere", self.out, "p", [("t01", "mix12", 101)], None, 24576)
        self.fleet.client = self.broker

    def follow(self):
        watched = run.Watched(self.fleet, "t", self.out)
        self.addCleanup(watched.close)
        watched.proc = unittest.mock.Mock()
        return watched

    def ask(self, watched, name, tokens):
        for event in (dict(type="message_start", message=dict(id=name, model=CFG["model"])), dict(type="message_delta", usage=dict(output_tokens=tokens))):
            watched.event(dict(type="stream_event", event=event))

    def until(self, check):
        end = time.monotonic() + 5
        while not check() and time.monotonic() < end:
            time.sleep(0.01)
        self.assertTrue(check())

    def test_tokens_and_requests_are_counted_live(self):
        watched, limit = self.follow(), CFG["budget"]["output_tokens"]
        self.ask(watched, "a", 20000)
        self.ask(watched, "b", limit - 20001)
        self.assertIsNone(watched.stop)
        self.ask(watched, "c", 5)
        self.assertEqual(watched.stop["reason"], "output_tokens")
        self.assertEqual(json.loads((self.out / "budget.json").read_text())["stop"], "output_tokens")
        self.assertEqual((watched.spent()["requests"], watched.spent()["output_tokens"]), (3, limit + 4))

    def test_cpu_limit_stops_the_work_but_not_the_model(self):
        watched = self.follow()
        self.broker.state["cpu_seconds"] = 10 + 1800
        kills = lambda: [body for path, body in self.broker.calls if body.get("argv") == ["sh", "-c", "kill -9 -1"]]
        self.until(kills)
        time.sleep(0.1)
        self.assertEqual(len(kills()), 1)
        self.broker.state["cpu_seconds"] += CFG["budget"]["tail_task_seconds"]
        self.until(lambda: len(kills()) == 2)
        self.assertIsNone(watched.stop)
        watched.proc.kill.assert_not_called()

    def test_only_a_client_that_ignores_the_limit_is_ended(self):
        watched = self.follow()
        self.broker.state["solve_seconds"] = 5 + CFG["budget"]["solve_seconds"]
        self.until(lambda: watched.stop)
        watched.proc.kill.assert_not_called()
        self.broker.state["solve_seconds"] += CFG["budget"]["grace_seconds"]
        self.until(lambda: watched.cut)
        watched.checked = True
        self.assertEqual(self.fleet.outcome({}, watched, -9, False), "complete")

    def test_other_models_make_a_run_invalid(self):
        watched = self.follow()
        self.assertEqual([self.fleet.outcome({}, watched, code, False) for code in (0, 1)], ["invalid", "infrastructure"])
        watched.checked = True
        watched.event(dict(type="result", result="done", usage={}, modelUsage={CFG["model"]: {}}))
        self.assertEqual(self.fleet.outcome({}, watched, 0, False), "complete")
        watched.event(dict(type="result", result="done", usage={}, modelUsage={CFG["model"]: {}, "claude-haiku-5-5": {}}))
        self.assertEqual(self.fleet.outcome({}, watched, 0, False), "invalid")

    def test_a_finished_run_can_be_scored(self):
        task, spec = self.fleet.pick(0)
        self.assertEqual(task, "p-t01-101-1")
        spec["attempt"].mkdir(parents=True)
        (spec["attempt"] / "truth").write_bytes(table(ROOT / CFG["cases"]["mix12"]))

        def play(fleet, task, spec):
            with unittest.mock.patch.object(run, "verify", lambda *_, **__: dict(equivalent=True, depth=3, ands=7)):
                watched = fleet.follow(task, spec)
                watched.close()
                (spec["attempt"] / "circuits").mkdir()
                (spec["attempt"] / "circuits/x.aig").write_bytes(b"")
                return dict(task=task, name="mix12", outcome=self.end, error=None, closed="finished")
        self.end = "complete"
        with unittest.mock.patch.object(agents.Fleet, "solve", play), \
                unittest.mock.patch.object(run, "verify", lambda *_, **__: dict(equivalent=True, depth=3, ands=7)):
            self.fleet.solve(task, spec)
        (self.out / "batch.json").write_text(json.dumps(dict(config=CFG | dict(seeds=[101], cases=dict(mix12="x")))))
        self.assertEqual(front_score.load(self.out), dict(mix12={101: [(3, 7)]}))
        self.assertIsNone(self.fleet.reason)
        record = self.out / "mix12/freehand-101/run.json"
        record.write_text(json.dumps(json.loads(record.read_text()) | dict(front=[])))
        self.assertEqual(front_score.load(self.out), dict(mix12={101: []}))  # Counts as a complete run.

    def test_refusals_are_counted_and_an_invalid_run_is_not_repeated(self):
        watched = self.follow()
        for reason in ("refusal", "end_turn"):
            watched.event(dict(type="stream_event", event=dict(type="message_start", message=dict(id=reason, model=CFG["model"]))))
            watched.event(dict(type="stream_event", event=dict(type="message_delta", delta=dict(stop_reason=reason))))
        self.assertEqual(watched.refusals, 1)
        folder = self.out / "case"
        for number, (outcome, settled) in enumerate((("infrastructure", False), ("invalid", True)), 1):
            (folder / f"attempt-{number}").mkdir(parents=True)
            (folder / f"attempt-{number}/run.json").write_text(json.dumps(dict(outcome=outcome)))
            self.assertEqual(run.settled(folder), settled)

    def test_a_refusal_that_ends_the_client_is_a_result(self):
        watched = self.follow()
        watched.checked = True
        for reason, expected in (("refusal", "complete"), ("end_turn", "infrastructure")):  # Both clients end with an error.
            watched.event(dict(type="stream_event", event=dict(type="message_start", message=dict(id=reason, model=CFG["model"]))))
            watched.event(dict(type="stream_event", event=dict(type="message_delta", delta=dict(stop_reason=reason))))
            self.assertEqual(self.fleet.outcome({}, watched, 1, False), expected)
        watched.proc.kill.assert_not_called()

    def test_a_client_that_changes_its_model_is_ended(self):
        for event in (dict(type="system", subtype="model_refusal_fallback", fallback_model="other"),
                      dict(type="stream_event", event=dict(type="message_start", message=dict(id="a", model="other")))):
            watched = self.follow()
            watched.checked = True
            watched.event(event)
            watched.proc.kill.assert_called()
            self.assertEqual(self.fleet.outcome({}, watched, -9, False), "invalid")

    def test_a_wrong_stored_circuit_stops_the_batch(self):
        task, spec = self.fleet.pick(0)

        def play(fleet, task, spec):
            spec["attempt"].mkdir(parents=True)
            fleet.follow(task, spec).close()
            return dict(task=task, name="mix12", outcome="complete", error=None, closed="finished")
        with unittest.mock.patch.object(agents.Fleet, "solve", play), \
                unittest.mock.patch.object(self.fleet, "front", side_effect=RuntimeError("a stored circuit is wrong")), \
                self.assertRaises(RuntimeError):
            self.fleet.solve(task, spec)
        self.assertIn("a stored circuit is wrong", self.fleet.reason)

    def test_paid_access_stops_everything(self):
        for name, stops in (("PATH", False), ("ANTHROPIC_MODEL", False), ("ANTHROPIC_API_KEY", True), ("ANTHROPIC_BASE_URL", True),
                            ("CLAUDE_CODE_USE_BEDROCK", True), ("https_proxy", True)):
            watched, self.fleet.reason = self.follow(), None
            watched.proc = subprocess.Popen(["/bin/sh", "-c", "echo; read x"], env={name: "secret", "HOME": "/"},
                                            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            watched.proc.stdout.readline()  # Before this it may still show the environment of its parent.
            try:
                watched.direct()
            finally:
                watched.proc.kill()
                watched.proc.communicate()
            with self.subTest(name):
                self.assertEqual(bool(self.fleet.reason), stops)
                self.assertNotIn("secret", str(self.fleet.reason))

    def test_the_client_does_not_learn_the_account(self):
        home = self.fleet.home = self.out / "login"
        (home / ".claude").mkdir(parents=True)
        (home / ".claude.json").write_text(json.dumps(dict(oauthAccount=dict(emailAddress="me@private.org", id=1))))
        env = self.fleet.environment("t")
        self.assertEqual((Path(env["HOME"]) / ".claude").resolve(), (home / ".claude").resolve())
        text = (Path(env["HOME"]) / ".claude.json").read_text()
        self.assertNotIn("me@private.org", text)
        self.assertEqual(json.loads(text)["oauthAccount"]["id"], 1)
        self.assertEqual((env["CLAUDE_CODE_DISABLE_ENVIRONMENT_INFO"], env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"]), ("1", "1"))
        self.assertTrue(self.fleet.hidden("t"))
        (Path(env["HOME"]) / ".claude.json").write_text((home / ".claude.json").read_text())  # The client fetched it again.
        self.assertFalse(self.fleet.hidden("t"))
        self.assertFalse(self.fleet.hidden("unknown"))

    def test_configuration_is_strict(self):
        path = self.out / "bad.json"
        for change in (dict(extra=1), dict(billing="api"), dict(seeds=[1, 1]), dict(cases={}), dict(profiles=["x"]),
                       dict(budget=CFG["budget"] | dict(requests=0)), dict(model="claude-fable-1")):
            path.write_text(json.dumps(CFG | change))
            with self.subTest(change), self.assertRaises(ValueError):
                run.load(path)

    def test_shipped_configurations(self):
        run.load(ROOT / "configs/agentq/freehand-check.json")
        self.assertEqual((CFG["model"], CFG["effort"], len(CFG["cases"]) * len(CFG["seeds"])), ("claude-opus-5-6", "high", 75))


if __name__ == "__main__":
    unittest.main()

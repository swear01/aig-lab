from contextlib import contextmanager
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import Mock, patch

from agentq.freehand import run
from agentq.mcp import Session
from harness.common import read
from harness.v4 import dispatch
from harness.v4.client import Guarded
from harness.v4.dispatch import derive
from harness.v4.fleet import Fleet
from harness.v5_report import analyse, closeness, mentions, verdict
from tests import fake_provider, test_agentq_codex

PLAN, V4 = (read(Path(f"configs/agentq/{name}.json")) for name in ("v5", "v4"))


class Preparation(unittest.TestCase):
    def test_only_the_general_tools_differ_from_v4(self):
        old, new = (derive(p, Path(), run.load(Path(p["base"]))["scale"], {}) for p in (V4, PLAN))
        self.assertEqual({k for k in old if old[k] != new[k]}, {"purpose", "prompt", "image", "seeds", "rules"})
        self.assertEqual({k for k in new["rules"] if old["rules"].get(k) != new["rules"][k]}, {"shell"})
        self.assertEqual(new["prompt"].replace(
            "python3, g++, cmake, abc, yosys, cadical, aig, and the headers of mockturtle and other lsils libraries "
            "(compile with lsils-cxx).", "python3, g++ and aig."), old["prompt"])
        self.assertEqual(PLAN["engine_commit"], V4["engine_commit"])

    def test_shell_of_v4_is_kept(self):
        fleet = Fleet.__new__(Fleet)
        fleet.cfg, fleet.out = {"rules": {"gate": {}, "shell": PLAN["shell"]}}, Path("/x/r0")
        with patch.object(run.Freehand, "command", return_value=["python3", "-m", "x", "{}", "out"]):
            settings = json.loads(fleet.command("t", {})[-2])
        client = Mock()
        client.call.return_value = {"id": 1, "state": "queued"}
        tools = Session(client, "t", {}, 1, 0)
        Guarded(settings | dict(model="fake", max_retries=0), tools, None)
        tools.act("shell", {"command": "true", "background": True})
        self.assertEqual(client.call.call_args.kwargs["argv"], ["sh", "-c", "true"])

    def test_launch_needs_authorization(self):
        with tempfile.TemporaryDirectory() as tmp, patch("sys.stderr"):
            path = Path(tmp) / "plan.json"
            path.write_text(json.dumps(PLAN | dict(authorization=None)))
            with patch("sys.argv", ["dispatch", tmp, "--plan", str(path), "--launch"]), self.assertRaises(SystemExit) as end:
                dispatch.main()
            self.assertEqual((end.exception.code, list(Path(tmp).iterdir())), (2, [path]))

    def test_launch_is_limited_to_the_authorized_seeds(self):
        with tempfile.TemporaryDirectory() as tmp, patch("sys.stderr"):
            path = Path(tmp) / "plan.json"
            path.write_text(json.dumps(PLAN | dict(authorization=dict(seeds=[101]))))
            for extra in ([], ["--seeds", "102"], ["--seeds", "101", "103"]):
                with patch("sys.argv", ["dispatch", tmp, "--plan", str(path), *extra, "--launch"]), \
                        self.assertRaises(SystemExit) as end:
                    dispatch.main()
                self.assertEqual((end.exception.code, list(Path(tmp).iterdir())), (2, [path]))
            with patch("sys.argv", ["dispatch", tmp, "--plan", str(path), "--seeds", "101", "--launch"]), \
                    self.assertRaises(FileNotFoundError):  # past the seed check, no host list
                dispatch.main()

    def test_pause_waits_for_the_counters_without_open_tunnels(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, events = Path(tmp).resolve(), []
            (root / "h").mkdir()
            (root / "pin").write_text("x")
            for name, data in {"plan.json": PLAN | dict(authorization=dict(seeds=[102, 103])), "digests.json": {}, "h/facts.json": {},
                               "hosts.json": [dict(host="h", prefix="s0", cases=["a"])]}.items():
                (root / name).write_text(json.dumps(data))
            counters = iter([True, False, True, True])  # Start, two reads during the pause, next seed.

            @contextmanager
            def connect(*_):
                events.append("open")
                yield
                events.append("close")

            def launch(root, host, seed):
                events.append(seed)
                if events.count(seed) == 1 and seed == 102:
                    (root / "quota.stop").touch()

            with patch("sys.argv", ["dispatch", tmp, "--plan", str(root / "plan.json"), "--seeds", "102", "103", "--launch"]), \
                    patch.object(dispatch, "git", side_effect=lambda *a: "x" if a[0] == "rev-parse" else ""), \
                    patch.object(dispatch, "derive", return_value=dict(cases={"a": tmp})), patch("builtins.print"), \
                    patch.object(dispatch, "kit", Mock(case=lambda p: (None, None), digests=lambda f: {})), \
                    patch.object(dispatch.run, "load"), patch.object(dispatch, "connect", connect), \
                    patch.object(dispatch, "launch", launch), \
                    patch.object(dispatch, "check_account", lambda *_: next(counters)), \
                    patch.object(dispatch, "Event", lambda: Mock(wait=lambda s: events.append("wait"))):
                (root / "digests.json").write_text(json.dumps({"a": {}}))
                dispatch.main()
            self.assertEqual(events, ["open", 102, "close", "wait", "wait", "open", 102, "close", "open", 103, "close"])
            self.assertTrue((root / "complete-102").exists() and (root / "complete-103").exists())
            self.assertFalse((root / "quota.stop").exists())

    @unittest.skipUnless(shutil.which("codex") and shutil.which("openssl"), "needs local client and openssl")
    def test_local_fake_only(self):
        case = test_agentq_codex.ClientTests()
        self.addCleanup(case.doCleanups)
        cfg = derive(PLAN, Path(), test_agentq_codex.CFG["scale"], {})
        with patch.object(test_agentq_codex, "CFG", cfg), patch.object(run, "Freehand", Fleet):
            outcome, watched, provider = case.solve(lambda body, n: fake_provider.say())
        self.assertEqual((outcome, watched.audit()), ("complete", []))
        inputs = provider.requests[0]["body"]["input"]
        self.assertEqual([part["text"] for item in inputs if item["type"] == "message" for part in item["content"]],
                         [cfg["system_prompt"], case.prompt])


class Report(unittest.TestCase):
    def test_scores(self):
        best = [[1, 8], [2, 4]]
        self.assertEqual(closeness(best, best), 1)
        self.assertAlmostEqual(closeness([[2, 8]], best), .5 / 2 / 1.5)
        refs = dict(best={"a": best, "b": best}, runs={m: {c: {"101": [[1, 16], [2, 8]]} for c in "ab"} for m in ("V1", "V2", "V3")})
        cfg = PLAN["comparison"] | dict(v4_seeds=[101])
        good = {c: {"101": best} for c in "ab"}
        out = analyse(refs, good, refs["runs"]["V2"], PLAN | dict(seeds=[101], comparison=cfg), [101])
        self.assertAlmostEqual(out["primary"]["differences"]["V5-V4"]["delta"], 1)
        self.assertAlmostEqual(out["iwls"]["differences"]["V5-V4"]["delta"], -.5)
        self.assertEqual((out["share"], out["scores agree"], out["verdict"]), (1, True, "breadth matters, mainly"))
        self.assertEqual(analyse(refs, good, good, PLAN | dict(comparison=cfg), [101])["verdict"], "pilot: no verdict")
        with self.assertRaises(ValueError):
            analyse(refs, good, good, PLAN | dict(comparison=cfg), [101, 102])
        with self.assertRaises(ValueError):
            analyse(refs, good, good, PLAN, [101])

    def test_verdict(self):
        for low, delta, high, expected in [(.01, .03, .05, "breadth matters"), (-.01, .0, .01, "breadth matters little"),
                                           (-.06, -.04, -.01, "general tools help"), (-.01, .02, .05, "undecided"),
                                           (.001, .015, .03, "undecided")]:
            self.assertEqual(verdict(dict(delta=delta, ci95=[low, high]), .09, PLAN["comparison"]), expected)

    def test_mentions(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "t.jsonl"
            path.write_text("".join(json.dumps(e) + "\n" for e in [
                dict(type="tool", name="shell", arguments=dict(command="abc -c 'read a.aig'; aig run balance a.aig")),
                dict(type="tool", name="submit", arguments=dict(paths=["abc"])), dict(type="assistant")]))
            self.assertEqual(mentions(path), {"abc": 1, "engine": 1})


if __name__ == "__main__":
    unittest.main()

"""The Freehand runner with the real Codex client and tests/fake_provider.py. No model is called. Skipped without the client."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import unittest.mock

from agentq.freehand import codex, isolation, run
from harness import front_score
from tests import fake_provider as fake
from tests.test_agentq_freehand import Broker, CFG as OPUS, Folder

ROOT = Path(__file__).resolve().parents[1]
CFG = run.load(ROOT / "configs/agentq/freehand-astra.json")
MODEL, CALL = CFG["model"], fake.use("shell")


class ConfigTests(unittest.TestCase):
    def test_astra_works_under_the_same_conditions(self):
        differ = {name for name in CFG if CFG[name] != OPUS[name]}
        self.assertEqual(differ, {"purpose", "authorization", "rules", "client", "model", "hold_seconds"})


    def test_astra_solves_the_other_cases_with_the_same_settings(self):
        rest = run.load(ROOT / "configs/agentq/freehand-astra-rest.json")
        self.assertEqual({name for name in CFG if CFG[name] != rest[name]}, {"purpose", "authorization", "rules", "cases"})
        self.assertEqual({name: text for name, text in CFG["rules"].items() if name != "choice"}, rest["rules"])
        self.assertEqual(len(rest["cases"]), 7)
        more = run.load(ROOT / "configs/agentq/freehand-astra-rest-extended.json")
        extended = run.load(ROOT / "configs/agentq/freehand-extended.json")
        self.assertEqual({name for name in rest if rest[name] != more[name]}, {"purpose", "authorization", "search", "cases"})
        self.assertEqual(more["search"], extended["search"])
        self.assertEqual(len(more["cases"]), 10)
        self.assertLessEqual(more["cases"].items(), extended["cases"].items())


    def test_opus_gets_the_newer_kit_on_the_cases_it_did_not_refuse(self):
        rest, extended, newer = (run.load(ROOT / f"configs/agentq/freehand-{name}.json") for name in ("astra-rest", "extended", "newer-kit"))
        self.assertEqual({name for name in newer if newer[name] != extended[name]}, {"purpose", "authorization", "rules", "cases"})
        self.assertEqual({name for name in newer["rules"] if newer["rules"][name] != extended["rules"][name]}, {"stages"})
        self.assertEqual(newer["cases"], rest["cases"])

    def test_astra_gets_the_newer_kit_on_the_first_batch(self):
        more, newer = (run.load(ROOT / f"configs/agentq/freehand-astra-{name}.json") for name in ("rest-extended", "newer-kit"))
        self.assertEqual({name for name in newer if newer[name] != more[name]}, {"purpose", "authorization", "rules", "cases"})
        self.assertEqual({name: text for name, text in newer["rules"].items() if name != "stages"}, more["rules"])
        self.assertEqual(newer["cases"], OPUS["cases"])


class RefusalTests(unittest.TestCase):
    def test_a_flagged_prompt_is_a_refusal_also_under_the_general_code(self):
        flagged = dict(codexErrorInfo="other", message="Invalid prompt: your prompt was flagged as potentially violating our usage policy.")
        for error, refused in ((flagged, True), (dict(codexErrorInfo="cyberPolicy", message="no"), True), (dict(codexErrorInfo="other", message="busy"), False)):
            talk = codex.Conversation(dict(model=MODEL, max_retries=1), None, None)
            talk.emit = unittest.mock.Mock()
            with self.assertRaises(codex.Ended):
                talk.fail(error)
            stops = [call.kwargs["event"]["delta"]["stop_reason"] for call in talk.emit.call_args_list
                     if call.kwargs.get("event", {}).get("type") == "message_delta"]
            self.assertEqual(stops, ["refusal"] if refused else [])


class ChoiceTests(Folder):
    def batch(self, model, runs):
        folder = self.out / model
        cases = sorted({name for name, _ in runs})
        for (name, seed), (refused, front) in runs.items():
            (folder / name / f"freehand-{seed}").mkdir(parents=True)
            (folder / name / f"freehand-{seed}/run.json").write_text(json.dumps(dict(
                seed=seed, mode="freehand", outcome="complete", refused=refused, front=[dict(depth=d, ands=a, equivalent=True) for d, a in front])))
        (folder / "batch.json").write_text(json.dumps(dict(config=dict(
            profiles=["freehand"], seeds=[1, 2], cases={name: f"data/{name}" for name in cases}))))
        return folder

    def test_a_case_with_any_refusal_is_chosen(self):
        runs = {("a", 1): (False, []), ("a", 2): (True, [(3, 9)]), ("b", 1): (False, []), ("b", 2): (False, [])}
        folder = self.batch("opus", runs)
        self.assertEqual(run.refused(folder), (dict(a="data/a"), True))
        for name, seed, found in (("a", 1, dict(a="data/a")), ("a", 2, {}), ("b", 1, dict(a="data/a"))):
            path = folder / name / f"freehand-{seed}/run.json"
            text = path.read_text()
            path.unlink()
            self.assertEqual(run.refused(folder), (found, False))
            path.write_text(text)

    def test_cases_join_until_the_source_has_ended(self):
        runs = {(name, seed): (False, []) for name in ("ex259", "ex264", "ex269") for seed in OPUS["seeds"]}
        source = self.batch("opus", runs)
        record = json.loads((source / "batch.json").read_text())
        record |= dict(commit="x", kit=run.kit.digests(run.kit.files(**OPUS["search"])[0]), config=OPUS | dict(cases={name: OPUS["cases"][name] for name in ("ex259", "ex264", "ex269")}))
        (source / "batch.json").write_text(json.dumps(record))

        def finish(name, seed, refused):
            (source / name / f"freehand-{seed}/run.json").write_text(json.dumps(dict(refused=refused)))
        late = source / "ex269/freehand-105/run.json"
        late.unlink()
        finish("ex264", 101, True)
        out, seen = self.out / "astra", []

        class Fake(run.Freehand):
            def run(self):
                for step in range(5):
                    if not self.more():
                        break
                    seen.append(list(self.jobs))
                    if step == 1:
                        finish("ex269", 105, True)  # The last run of all is the first refusal of its case.
                return dict(step=step)

        class Stopped(Fake):
            def run(self):
                self.more()
                return {}
        argv = ["run", "--config", str(ROOT / "configs/agentq/freehand-astra.json"), "--broker-config",
                str(ROOT / "configs/agentq/freehand-host.json"), "--host", str(source / "batch.json"), "--socket", "s",
                "--client-home", str(self.out), "--out", str(out), "--prefix", "a1", "--refused-in", str(source), "--seeds", "101", "102"]
        with unittest.mock.patch("sys.argv", argv), unittest.mock.patch("builtins.print"), \
                unittest.mock.patch.object(run.subprocess, "check_output", return_value="1"), \
                unittest.mock.patch.object(run, "totals", return_value={}):
            run.main(Stopped)
            record = json.loads((out / "batch.json").read_text())
            self.assertEqual((list(record["config"]["cases"]), record["choice_ended"]), (["ex264"], False))
            with self.assertRaisesRegex(ValueError, "may still join"):
                front_score.load(out)
            text = (source / "batch.json").read_text()
            (source / "batch.json").write_text(json.dumps(json.loads(text) | dict(kit={})))
            with self.assertRaises(SystemExit), unittest.mock.patch("sys.stderr"):  # Another search program.
                run.main(Fake)
            (source / "batch.json").write_text(text)
            run.main(Fake)  # Goes on with the same batch.
        first, second = ([(code, name, seed) for seed in (101, 102)] for code, name in (("t02", "ex264"), ("t03", "ex269")))
        self.assertEqual((seen[0], seen[-1]), (first, first + second))
        record = json.loads((out / "batch.json").read_text())
        self.assertEqual((list(record["config"]["cases"]), record["choice_ended"]), (["ex264", "ex269"], True))
        self.assertEqual(record["cases"].keys(), {"ex264", "ex269"})

    def test_the_hosts_probe_only_accepts_local_names(self):
        path = self.out / "hosts"
        script = isolation.PROBES["hosts"].replace("/etc/hosts", str(path))
        for text, blocked in (("127.0.0.1 localhost\n::1 localhost ip6-localhost\n# 10.0.0.1 x\n\n127.0.1.1 box\n", True),
                              ("127.0.0.1 localhost\n10.0.0.1 server\n", False)):
            path.write_text(text)
            self.assertEqual(subprocess.run(["sh", "-c", script], capture_output=True).returncode != 0, blocked)

    def test_a_chosen_case_is_replaced_as_a_whole(self):
        opus = self.batch("opus", {(name, seed): (False, [(3, 20)]) for name in "ab" for seed in (1, 2)})
        astra = self.batch("astra", {("a", seed): (False, [(3, 10)]) for seed in (1, 2)})
        config, best, out = (self.out / name for name in ("config.json", "best.json", "report.json"))
        config.write_text((ROOT / "configs/baseline/score.json").read_text())
        for args in (["best", "--runs", str(opus), str(astra), "--out", str(best)],
                     ["score", "--best", str(best), "--runs", f"opus={opus}", f"both={opus}+{astra}", "--out", str(out)]):
            with unittest.mock.patch("sys.argv", ["front_score", *args[:1], "--config", str(config), *args[1:]]), unittest.mock.patch("builtins.print"):
                front_score.main()
        report = json.loads(out.read_text())
        self.assertEqual(report["replaced"], dict(both=dict(a=str(astra))))
        self.assertEqual([round(report["methods"][name]["mean"], 6) for name in ("opus", "both")], [0.5, 0])


@unittest.skipUnless(shutil.which("codex") and shutil.which("openssl"), "needs the client and openssl")
class ClientTests(unittest.TestCase):
    def solve(self, answer, reason=None, **pages):
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        out = Path(temp.name)
        fake.codex_login(out / "login")
        (out / "login/.codex/AGENTS.md").write_text("The user's own instructions are private.\n")
        (out / "login/.local").symlink_to(Path.home() / ".local")
        provider = fake.Provider(out, answer, fake.codex_pages(**pages))
        self.addCleanup(provider.close)
        fleet = run.Freehand(CFG | dict(max_retries=1), out / "socket", out, "p", [("t01", "mix12", 101)], out / "login", 65536)
        fleet.client = Broker()
        environment = fleet.environment
        with unittest.mock.patch.dict(os.environ, OPENAI_API_KEY="secret", CODEX_API_KEY="secret", OPENAI_BASE_URL="http://x"):
            env = environment("t")
        self.assertNotIn("secret", str(env))

        def direct(watched):  # It would rightly stop a client that has a proxy.
            watched.checked = True
        task, spec = fleet.pick(0)
        self.prompt = spec["prompt"]
        spec["attempt"].mkdir(parents=True)
        (spec["attempt"] / "truth").write_text("")
        with unittest.mock.patch.object(fleet, "environment", lambda task: env | provider.env), \
                unittest.mock.patch.object(run.Watched, "direct", direct):
            watched, code, _, late = fleet.play(task, spec)
        self.fleet, self.log = fleet, (out / f"{task}.jsonl").read_text()
        self.assertRegex(str(fleet.reason), reason or "^None$", self.log)
        return fleet.outcome(spec, watched, code, late), watched, provider

    def test_work_with_tools_is_recorded(self):
        outcome, watched, provider = self.solve(lambda body, number: CALL if number < 3 else fake.say())
        self.assertEqual((outcome, watched.text, watched.audit()), ("complete", "Done.", []))
        self.assertEqual((watched.spent()["requests"], watched.spent()["output_tokens"]), (3, 15))
        self.assertEqual(provider.models(), [MODEL] * 3)
        first = provider.requests[0]["body"]
        self.assertEqual(first["reasoning"]["effort"], CFG["effort"])
        offered, *said = [item for item in first["input"] if item["type"] in ("additional_tools", "message")]
        self.assertEqual([tool["name"] for space in offered["tools"] for tool in space["tools"]], ["shell", "wait", "submit"])
        self.assertEqual([part["text"] for item in said for part in item["content"]], [CFG["system_prompt"], self.prompt])
        text = json.dumps([request["body"] for request in provider.requests])
        self.assertIn("unknown tool or arguments", text)  # The answer of the tool server.
        for private in ("user@example.com", "own instructions", str(Path.home()), os.uname().nodename):
            self.assertNotIn(private, text)
        self.fleet.followed["t"] = watched
        self.assertTrue(self.fleet.hidden("t"))

    def test_a_refusal_ends_the_run_with_its_result(self):
        for category in ("cyber_policy", "bio_policy", "misalignment_policy_violation"):
            for first in (1, 3):
                with self.subTest(category, first=first):
                    outcome, watched, provider = self.solve(lambda body, number: CALL if number < first else fake.refuse(category))
                    self.assertEqual((outcome, watched.refused, watched.refusals, watched.audit()), ("complete", True, 1, []), self.log)
                    self.assertEqual(set(provider.models()), {MODEL})

    def test_a_change_of_model_makes_the_run_invalid(self):
        outcome, watched, provider = self.solve(lambda body, number: CALL | dict(served="gpt-6.2-sol"))
        self.assertEqual((outcome, watched.audit()), ("invalid", ["other models: ['gpt-6.2-sol']"]), self.log)
        self.assertLessEqual(len(provider.requests), 2)

    def test_a_failed_start_is_tried_again(self):
        class Late(dict):  # The account cannot be read at first.
            asked = 0

            def get(self, path):
                self.asked += path.endswith("accounts/check")
                return None if self.asked == 1 and path.endswith("accounts/check") else super().get(path)
        pages = Late(fake.codex_pages())
        with unittest.mock.patch.object(fake, "codex_pages", lambda: pages):
            outcome, watched, provider = self.solve(lambda body, number: fake.say())
        self.assertGreater(pages.asked, 1)
        self.assertEqual((outcome, len(provider.requests)), ("complete", 1))

    def test_a_full_subscription_opens_no_run_and_uses_no_credits(self):
        for credits, reason in ((False, "limit reached"), (True, "paid overage")):
            with self.subTest(credits=credits):
                outcome, _, provider = self.solve(lambda body, number: fake.say(), reason, used=99 if credits else 100, credits=credits)
                self.assertEqual((outcome, provider.requests), ("infrastructure", []))


if __name__ == "__main__":
    unittest.main()

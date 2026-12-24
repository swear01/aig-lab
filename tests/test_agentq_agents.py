"""The model-facing parts, without a model."""

import json
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
import unittest.mock

from agentq import agents, config, mcp
from agentq.client import Client, Rejected

ROOT = Path(__file__).resolve().parents[1]
CFG = agents.load(ROOT / "configs/agentq/haiku.json")
STATUS = dict(tasks=2, leases={}, heavy_slots=2, admitting=True, free_mib=100, cpu=dict(busy=100, total=1000))


class Broker:
    def __init__(self):
        self.calls, self.job = [], dict(id=1, task="t", state="done", reason=None, exit=0, output="hi", truncated=False)

    timeout = 60

    def call(self, method, path, **body):
        self.calls.append((method, path.split("?")[0], body))
        return dict(self.job)


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.broker = Broker()
        self.session = mcp.Session(self.broker, "t", CFG["tools"], 2, 0)

    def text(self, name="shell", **args):
        return self.session.handle("tools/call", dict(name=name, arguments=args))["content"][0]["text"]

    def test_model_time_is_reported_around_each_call(self):
        self.assertIn("hi", self.text(command="ls", mem=100))
        usage = [body["active"] for _, path, body in self.broker.calls if path.endswith("/usage")]
        self.assertEqual(usage, [False, True])

    def test_wrap_up_then_closed(self):
        texts = [self.text(command="ls") for _ in range(5)]
        self.assertEqual([CFG["tools"]["wrap_up"] in text for text in texts], [False, True, False, False, False])
        self.assertEqual(texts[4], CFG["tools"]["closed"])

    def test_unfinished_job_names_its_id(self):
        self.broker.job["state"] = "queued"
        self.assertIn("wait with job 1", self.text(command="sleep 9"))

    def test_jobs_of_other_tasks_stay_hidden(self):
        self.broker.job["task"] = "other"
        self.assertEqual(self.text("wait", job=1), "no such job")

    def test_bad_arguments(self):
        for params in (dict(name="rm"), dict(name="shell", arguments={}), dict(name="shell", arguments=dict(command=1)),
                       dict(name="shell", arguments=dict(command="ls", image="x")), dict(name="shell", arguments=["command"]),
                       dict(name="wait", arguments=dict(job=1.5)), dict(name="wait", arguments=dict(job=None))):
            self.assertTrue(self.session.handle("tools/call", params)["isError"])


class FleetTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.fleet = agents.Fleet(CFG, "/nowhere", Path(temp.name), "p", 1)
        self.run_ = agents.Run(self.fleet)

    def test_limits_stop_new_tasks_and_overage_kills(self):
        killed = []
        self.fleet.procs.add(type("P", (), dict(kill=lambda _: killed.append(1)))())
        self.run_.event(dict(type="rate_limit_event", rate_limit_info=dict(status="allowed", rateLimitType="x")))
        self.assertFalse(self.fleet.stop.is_set())
        self.run_.event(dict(type="rate_limit_event", rate_limit_info=dict(status="rejected", rateLimitType="x")))
        self.assertTrue(self.fleet.stop.is_set())
        self.assertEqual(killed, [])
        self.run_.event(dict(type="rate_limit_event", rate_limit_info=dict(isUsingOverage=True, rateLimitType="x")))
        self.assertEqual(killed, [1])

    def test_unrelated_retries_do_not_stop_the_run(self):
        self.run_.event(dict(type="system", subtype="api_retry", error="failed to generate"))
        self.assertEqual((self.fleet.target, self.fleet.throttles), (4, 0))
        self.run_.event(dict(type="result", is_error=True, result="API Error: overloaded after 4291 tokens"))
        self.assertFalse(self.fleet.stop.is_set())

    def test_throttling_halves_once_per_burst_and_blocks_growth(self):
        now = 100.0
        with unittest.mock.patch("time.monotonic", lambda: now):
            for now, target in ((100.0, 2), (101.0, 2), (120.0, 2), (131.0, 1), (170.0, 1)):
                self.run_.event(dict(type="system", subtype="api_retry", error="rate_limit"))
                self.assertEqual(self.fleet.target, target)
            for now, target in ((469.0, 1), (471.0, 2)):
                self.fleet.adapt([STATUS | dict(tasks=1)] * 2)
                self.assertEqual(self.fleet.target, target)
        self.assertFalse(self.fleet.stop.is_set())
        self.run_.event(dict(type="result", is_error=True, result="API Error: 429 rate_limit_error"))
        self.assertTrue(self.fleet.stop.is_set())

    def test_target_follows_the_load(self):
        scale = dict(CFG["scale"], start=8, max=40, grow=0.5, cpu_busy=0.95)
        calm = dict(agents=20, waiting=0, cpu=0.5, room=True, throttled=False)
        for change, target in ((dict(), 30), (dict(waiting=1.5), 20), (dict(waiting=3), 13), (dict(cpu=0.97), 20),
                               (dict(room=False), 20), (dict(agents=15), 20), (dict(agents=30, waiting=3), 20), (dict(throttled=True, waiting=3), 20)):
            with self.subTest(change):
                self.assertEqual(agents.resize(20, scale, calm | change), target)
        self.assertEqual(agents.resize(30, scale, calm | dict(agents=30)), 40)
        self.assertEqual(agents.resize(9, scale, calm | dict(agents=9, waiting=3)), 8)
        self.assertEqual(agents.resize(2, scale, calm | dict(agents=2, waiting=3)), 2)

    def test_load_is_measured_over_the_period(self):
        later = STATUS | dict(tasks=4, leases=dict(wait_heavy=6), cpu=dict(busy=130, total=1100))
        self.fleet.adapt([STATUS])
        self.assertEqual(self.fleet.target, 4)
        self.fleet.adapt([STATUS, later])
        row = json.loads((self.fleet.out / "scale.jsonl").read_text())
        self.assertEqual((row["agents"], row["waiting"], row["cpu"], row["before"], row["after"]), (4, 1.5, 0.3, 4, 4))

    def test_never_more_agents_than_the_target(self):
        self.fleet.cfg = CFG | dict(stagger_seconds=0)
        self.fleet.total, self.fleet.target = 12, 3
        lock, now, most, done = threading.Lock(), [0], [0], []

        def solve(task, spec):
            with lock:
                now[0] += 1
                most[0] = max(most[0], now[0])
            time.sleep(0.02)
            with lock:
                now[0] -= 1
                done.append(task)
            return dict(task=task, outcome="correct")
        self.fleet.solve = solve
        self.fleet.open()
        self.assertEqual((most[0], len(set(done))), (3, 12))

    def test_no_client_starts_after_a_stop(self):
        self.fleet.client = Broker()

        def halt(method, path, **body):
            self.fleet.halt("limit")
            return {}
        self.fleet.client.call = halt
        with unittest.mock.patch("subprocess.Popen") as popen:
            self.fleet.worker(0)
        popen.assert_not_called()
        self.assertEqual(self.fleet.rows[0]["outcome"], "not opened")

    def test_failed_client_start_closes_the_task(self):
        self.fleet.client = Broker()
        with unittest.mock.patch("subprocess.Popen", side_effect=FileNotFoundError("claude")):
            self.fleet.worker(0)
        self.assertEqual(self.fleet.client.calls[-1][1], "/tasks/p-0/finish")
        self.assertEqual(self.fleet.rows[0]["outcome"], "infrastructure")

    def test_incomplete_configuration_is_refused(self):
        path = self.fleet.out / "bad.json"
        for change in (dict(model="Claude-FABLE-9"), dict(tasks=[]), dict(tasks=[dict(name="a", answer="1")]),
                       dict(tools={**CFG["tools"], "grace_calls": "2"}), dict(scale={**CFG["scale"], "start": 99}),
                       dict(scale={**CFG["scale"], "start": 0})):
            path.write_text(json.dumps(CFG | change))
            with self.subTest(change), self.assertRaises(ValueError):
                agents.load(path)

    def test_answer_formats(self):
        spec = dict(name="a", prompt="", answer="724")
        self.fleet.client.call = lambda *_, **__: dict(state="closed", reason="finished")
        for text, outcome in (("ANSWER: 724", "correct"), ("**ANSWER:** `724`.", "correct"), ("ANSWER: **7,24**", "correct"),
                              ("ANSWER: 7240", "wrong"), ("724", "wrong")):
            self.run_.text = text
            self.fleet.play = lambda *_: (self.run_, 0, 1.0, False)
            with self.subTest(text):
                self.assertEqual(self.fleet.solve("t", spec)["outcome"], outcome)

    def test_a_host_that_never_admits_ends_the_run(self):
        self.fleet.cfg = CFG | dict(task_seconds=0)

        def refuse(*_, **__):
            raise Rejected(503, "disk is low")
        self.fleet.client.call = refuse
        self.fleet.worker(0)
        self.assertIn("disk is low", self.fleet.reason)

    def test_truncated_reply_is_a_connection_error(self):
        path = str(self.fleet.out / "sock")
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(path)
            server.listen()

            def answer():
                with server.accept()[0] as conn:
                    conn.recv(4096)
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 50\r\n\r\n{")
            thread = threading.Thread(target=answer)
            thread.start()
            with self.assertRaises(ConnectionError):
                Client(path, timeout=5).call("GET", "/status")
            thread.join()

    def test_runner_failure_is_recorded(self):
        def fail(*_):
            raise OSError("broker is gone")
        self.fleet.solve = fail
        self.fleet.worker(0)
        self.assertEqual(self.fleet.rows[0]["outcome"], "infrastructure")

    def test_client_must_use_the_subscription(self):
        tools = ["mcp__lab__shell", "mcp__lab__wait"]
        self.run_.event(dict(type="system", subtype="init", apiKeySource="none", model=CFG["model"], tools=tools))
        self.assertIsNone(self.fleet.reason)
        self.run_.event(dict(type="system", subtype="init", apiKeySource="ANTHROPIC_API_KEY", model=CFG["model"], tools=tools))
        self.assertIn("subscription", self.fleet.reason)

    def test_environment_and_command(self):
        with unittest.mock.patch.dict("os.environ", ANTHROPIC_API_KEY="x", CLAUDE_CODE_AUTO_COMPACT_WINDOW="9"):
            env = agents.environment(CFG)
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertEqual(env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"], "100000")
        line = agents.command(CFG, "/s", "t")
        self.assertEqual(line[line.index("--system-prompt") + 1], CFG["system_prompt"])
        json.loads(line[line.index("--mcp-config") + 1])

    def test_shipped_configurations_load(self):
        agents.load(ROOT / "configs/agentq/haiku-large.json")
        for name in ("smoke", "pilot", "dedicated"):
            config.load(ROOT / f"configs/agentq/{name}.json")


if __name__ == "__main__":
    unittest.main()

"""The model-facing parts, without a model."""

import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock

from agentq import agents, config, mcp
from agentq.client import Client, Rejected

ROOT = Path(__file__).resolve().parents[1]
CFG = agents.load(ROOT / "configs/agentq/haiku.json")
STATUS = dict(agents=2, tasks=99, leases={}, queue=dict(p95=0, oldest=0), admitting=True, free_mib=100, cpu=dict(busy=100, total=1000))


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

    def test_throttling_pauses_opening_and_halves_once_per_burst(self):
        now, limit = 1000.0, dict(type="system", subtype="api_retry", error="rate_limit")
        with unittest.mock.patch("time.monotonic", lambda: now):
            self.assertFalse(self.fleet.limited())
            for now, target in ((1000.0, 2), (1001.0, 2), (1119.0, 2), (1121.0, 1)):
                self.run_.event(limit)
                self.assertEqual((self.fleet.target, self.fleet.limited()), (target, True))
            for now, target in ((1240.0, 1), (1242.0, 2)):
                self.fleet.adapt([STATUS | dict(agents=1)] * 2)
                self.assertEqual(self.fleet.target, target)
            self.assertFalse(self.fleet.limited())
            self.fleet.fixed = self.fleet.target = 7
            self.run_.event(limit)
            self.fleet.adapt([STATUS | dict(agents=7, queue=dict(p95=99, oldest=99))] * 2)
            self.assertEqual((self.fleet.target, self.fleet.limited()), (7, True))
        self.assertFalse(self.fleet.stop.is_set())
        self.run_.event(dict(type="result", is_error=True, result="API Error: 429 rate_limit_error"))
        self.assertTrue(self.fleet.stop.is_set())

    def test_target_follows_the_queue_time(self):
        scale = dict(CFG["scale"], start=8, max=40, grow=0.5, grow_settled=0.1, queue_low_seconds=10,
                     queue_high_seconds=45, cpu_busy=0.95)
        calm = dict(agents=20, queue=0, oldest=0, cpu=0.5, room=True, throttled=False, settled=False)
        for change, target in ((dict(), 30), (dict(settled=True), 22), (dict(queue=20), 20), (dict(oldest=20), 30),
                               (dict(queue=50), 13), (dict(oldest=50), 13), (dict(cpu=0.97), 20), (dict(room=False), 20),
                               (dict(agents=15), 20), (dict(agents=30, queue=50), 20), (dict(throttled=True, queue=50), 20)):
            with self.subTest(change):
                self.assertEqual(agents.resize(20, scale, calm | change), target)
        for agent, change, target in ((30, dict(), 40), (9, dict(queue=50), 8), (2, dict(queue=50), 2), (4, dict(settled=True), 5)):
            self.assertEqual(agents.resize(agent, scale, calm | dict(agents=agent) | change), target)

    def test_load_is_measured_over_the_period(self):
        waited = STATUS | dict(agents=4, queue=dict(p95=3, oldest=60), cpu=dict(busy=115, total=1050))
        later = STATUS | dict(agents=4, queue=dict(p95=20, oldest=0), cpu=dict(busy=130, total=1100))
        self.fleet.adapt([STATUS])
        self.assertEqual(self.fleet.target, 4)
        self.fleet.adapt([STATUS, waited, later])
        row = json.loads((self.fleet.out / "scale.jsonl").read_text())
        self.assertEqual({name: row[name] for name in ("agents", "queue", "oldest", "cpu", "before", "after")},
                         dict(agents=4, queue=20, oldest=60, cpu=0.3, before=4, after=4))
        self.fleet.adapt([STATUS | dict(agents=4), waited])
        self.assertEqual((self.fleet.target, self.fleet.settled), (4, False))  # Never below the start.

    def test_run_polls_the_broker_and_grows(self):
        self.fleet.cfg = CFG | dict(stagger_seconds=0, scale=CFG["scale"] | dict(start=1, every_seconds=1, grow=1))
        self.fleet.total, self.fleet.target, paths, sleep = 6, 1, [], time.sleep

        def call(_, path):
            paths.append(path)
            return STATUS | dict(queue=dict(p95=0, oldest=99 if len(paths) == 1 else 0))
        self.fleet.client.call = call
        self.fleet.solve = lambda task, _: sleep(0.5) or dict(task=task, outcome="correct")
        with unittest.mock.patch("time.sleep", lambda _: sleep(0.05)):
            summary = self.fleet.run()
        self.assertEqual((set(paths), summary["outcomes"]), ({"/status?window=1"}, dict(correct=6)))
        rows = [json.loads(line) for line in (self.fleet.out / "scale.jsonl").read_text().splitlines()]
        self.assertEqual((rows[0]["oldest"], rows[0]["before"]), (99, 1))
        self.assertGreater(summary["target"], 1)
        self.assertFalse(self.fleet.crowded)
        self.assertEqual(len((self.fleet.out / "status.jsonl").read_text().splitlines()), len(paths))

    def test_nothing_opens_while_work_queues_too_long(self):
        self.fleet.cfg, self.fleet.crowded, opened = CFG | dict(stagger_seconds=0), True, threading.Event()
        self.fleet.worker = lambda _: opened.set()
        thread = threading.Thread(target=self.fleet.open)
        thread.start()
        self.assertFalse(opened.wait(0.3))
        self.fleet.crowded = False
        self.assertTrue(opened.wait(5))
        thread.join()

    def test_expired_cache_is_counted_once(self):
        def ask(number, read, written, short=0):
            usage = dict(cache_read_input_tokens=read, cache_creation_input_tokens=written,
                         cache_creation=dict(ephemeral_5m_input_tokens=short))
            for _ in range(2):  # Several events may carry the same request.
                self.run_.event(dict(type="assistant", message=dict(id=number, usage=usage)))
        ask(1, 0, 1000)
        ask(2, 1000, 200)
        self.assertEqual(self.run_.cache, dict(rewrites=0, rewritten_tokens=0, written_5m_tokens=0))
        ask(3, 0, 1300, 1300)
        self.assertEqual(self.run_.cache, dict(rewrites=1, rewritten_tokens=1200, written_5m_tokens=1300))
        self.run_.event(dict(type="system", subtype="compact_boundary"))
        ask(4, 100, 300)
        self.assertEqual(self.run_.cache["rewrites"], 1)
        self.run_.event(dict(type="assistant", message=dict(id=5, usage=dict(cache_read_input_tokens=400,
                                                                             cache_creation_input_tokens=50))))
        self.assertEqual(self.run_.cache["written_5m_tokens"], 1350)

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
        with unittest.mock.patch("subprocess.Popen", side_effect=FileNotFoundError("claude")), \
                unittest.mock.patch.object(agents.Run, "close") as close:
            self.fleet.worker(0)
        close.assert_called_once()
        self.assertEqual(self.fleet.client.calls[-1][1], "/tasks/p-0/finish")
        self.assertEqual(self.fleet.rows[0]["outcome"], "infrastructure")

    def test_a_task_that_cannot_be_described_is_reported(self):
        with unittest.mock.patch.object(self.fleet, "pick", side_effect=ValueError("bad case")):
            self.fleet.worker(0)
        self.assertEqual(self.fleet.rows[0]["outcome"], "infrastructure")
        self.assertIn("bad case", self.fleet.reason)

    def test_foreign_plugins_and_directories_stop_the_run(self):
        init = dict(type="system", subtype="init", apiKeySource="none", model=self.fleet.cfg["model"],
                    tools=list(self.fleet.tools), mcp_servers=[dict(name="lab")], skills=[], slash_commands=[],
                    plugins=[dict(name="x", path="builtin")], additional_directories=[])
        agents.Run(self.fleet).event(init)
        self.assertIsNone(self.fleet.reason)
        for change in (dict(plugins=[dict(name="x", path="/home/x")]), dict(additional_directories=["/home/x"])):
            self.fleet.reason = None
            agents.Run(self.fleet).event(init | change)
            self.assertIn("unexpected", self.fleet.reason)

    def test_incomplete_configuration_is_refused(self):
        path = self.fleet.out / "bad.json"
        for change in (dict(model="Claude-FABLE-9"), dict(tasks=[]), dict(tasks=[dict(name="a", answer="1")]),
                       dict(tools={**CFG["tools"], "grace_calls": "2"}), dict(scale={**CFG["scale"], "start": 99}),
                       dict(scale={**CFG["scale"], "start": 0}), dict(scale={**CFG["scale"], "grow": float("nan")})):
            path.write_text(json.dumps(CFG | change))
            with self.subTest(change), self.assertRaises(ValueError):
                agents.load(path)

    def test_client_that_lingers_after_its_answer_is_ended(self):
        client = "import json, time; print(json.dumps(dict(type='result', result='ANSWER: 1')), flush=True); time.sleep(60)"
        self.fleet.client = Broker()
        wait = subprocess.Popen.wait
        with unittest.mock.patch("agentq.agents.command", lambda *_, **__: [sys.executable, "-c", client]), \
                unittest.mock.patch.object(subprocess.Popen, "wait", lambda proc, limit=None: wait(proc, limit and 0.1)):
            run, code, wall, late = self.fleet.play("p-0", dict(prompt=""))
        self.assertEqual((run.text, code, late), ("ANSWER: 1", 0, False))
        self.assertLess(wall, 30)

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
        init = dict(type="system", subtype="init", apiKeySource="none", model=CFG["model"], tools=tools,
                    mcp_servers=[dict(name="lab")], skills=[], slash_commands=[])
        self.run_.event(init)
        self.assertIsNone(self.fleet.reason)
        for change, word in ((dict(apiKeySource="ANTHROPIC_API_KEY"), "subscription"), (dict(tools=[*tools, "Read"]), "Read"),
                             (dict(mcp_servers=[dict(name="lab"), dict(name="mail")]), "mail"), (dict(skills=["x"]), "skills")):
            self.fleet.reason = None
            self.run_.event(init | change)
            self.assertIn(word, self.fleet.reason)

    def test_environment_and_command(self):
        with unittest.mock.patch.dict("os.environ", ANTHROPIC_API_KEY="x", CLAUDE_CODE_AUTO_COMPACT_WINDOW="9"):
            env = agents.environment(CFG)
            local = agents.environment(CFG, Path("/local"))
        self.assertNotEqual(env["HOME"], "/local")
        self.assertEqual((local["HOME"], local["XDG_CACHE_HOME"]), ("/local", "/local/cache"))
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertEqual(env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"], "100000")
        line = self.fleet.command("t", None)
        self.assertEqual(line[line.index("--system-prompt") + 1], CFG["system_prompt"])
        json.loads(line[line.index("--mcp-config") + 1])

    def test_shipped_configurations_load(self):
        agents.load(ROOT / "configs/agentq/haiku-large.json")
        for name in ("smoke", "pilot", "dedicated", "freehand-host"):
            config.load(ROOT / f"configs/agentq/{name}.json")


if __name__ == "__main__":
    unittest.main()

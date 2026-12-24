"""Scheduler tests without containers: policy, configuration, clocks and recovery."""

import copy
import json
import logging
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
import unittest.mock

from agentq import config, policy
from agentq.broker import Broker, Refused
from agentq.docker import BackendError, Docker, Gone, V1
from agentq.policy import Lease
from agentq.store import Store

ROOT = Path(__file__).resolve().parents[1]
CFG = config.load(ROOT / "configs/agentq/smoke.json")  # 2 light slots, 1 heavy slot, 384 MiB beside the light lane


class Crash(BaseException):
    """The broker process dies here."""


class Misuse(BaseException):
    """The broker used a container in a way that a real runtime refuses."""


class Fake:
    """Containers whose jobs burn one CPU second per second until told to end."""

    def __init__(self, clock):
        self.clock, self.boxes, self.log, self.crash = clock, {}, [], None

    def _call(self, name, task):
        """Die before or after the n-th call, like a broker killed around a container operation."""
        self.log.append((name, task))
        if self.crash and self.crash[0] == len(self.log):
            if self.crash[1] == "before":
                raise Crash
            return True

    def _done(self, die):
        if die:
            raise Crash

    def box(self, task):
        if task not in self.boxes:
            raise Gone(task)
        return self.boxes[task]

    def pass_time(self, seconds):
        self.clock.now += seconds
        for box in list(self.boxes.values()):
            for job in list(box["jobs"].values()):
                if job["code"] is None and not box["paused"]:
                    box["cpu"] += seconds
                    job["left"] -= seconds
                    if job["left"] <= 0:
                        job["code"] = 0

    def create(self, task, image, mib):
        die = self._call("create", task)
        self.boxes.setdefault(task, dict(paused=False, limit=mib, usage=1, cpu=0, oom=0, extra=0, jobs={}, starts=[]))
        self._done(die)

    def remove(self, task):
        die = self._call("remove", task)
        self.boxes.pop(task, None)
        self._done(die)

    def names(self):
        return set(self.boxes)

    def freeze(self, task, on):
        die = self._call("freeze", task)
        self.box(task)["paused"] = on
        self._done(die)

    def limit(self, task, mib, cpus, weight):
        die = self._call("limit", task)
        self.box(task)["limit"] = mib
        self._done(die)

    def start(self, task, job, argv, env):
        die = self._call("start", task)
        box = self.box(task)
        if box["paused"]:
            raise Misuse("started a job in a frozen container")
        if job not in box["jobs"]:
            box["jobs"][job] = dict(code=None, left=float(argv[0]))
            box["starts"].append(job)
        self._done(die)
        return str(job)

    def poll(self, task, job, run):
        box = self.box(task)
        if job not in box["jobs"]:
            return "absent", None
        code = box["jobs"][job]["code"]
        return ("running", None) if code is None else ("done", code)

    def output(self, task, job, limit):
        die = self._call("output", task)
        if self.box(task)["paused"]:
            raise Misuse("read from a frozen container")
        self._done(die)
        return b"out", False

    def forget(self, task, job):
        self._done(self._call("forget", task))

    def kill(self, task, job=None):
        die = self._call("kill", task)
        box = self.box(task)
        if box["paused"]:
            raise Misuse("killed in a frozen container")
        for name, item in box["jobs"].items():
            if item["code"] is None and job in (None, name):
                item["code"] = 137
        box["extra"] = 0 if job is None else box["extra"]
        self._done(die)

    def sample(self, task):
        box = self.box(task)
        procs = sum(job["code"] is None for job in box["jobs"].values()) + box["extra"]
        return dict(cpu=box["cpu"], usage=box["usage"], peak=box["usage"], oom=box["oom"], procs=procs)


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


class BrokerTests(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root, self.clock = Path(temp.name), Clock()
        self.fake, self.host = Fake(self.clock), dict(available=1e6, psi=0.0, disk=1e6)
        self.cfg = copy.deepcopy(CFG)
        self.cfg["service"]["wait_seconds"] = 0.001
        self.stores = []
        self.addCleanup(lambda: [store.close() for store in self.stores])
        self.boot()

    def boot(self):
        self.stores.append(Store(self.root / "state.db"))
        self.broker = Broker(self.cfg, self.stores[-1], lambda *_: self.fake, self.root, self.clock, lambda _: dict(self.host))
        self.broker.memory = dict(self.host)
        self.broker.recover()

    def step(self, seconds=0.1, times=1):
        """Two rounds, because a request seen in one round is granted in the next."""
        for _ in range(times):
            self.broker.tick()
            self.broker.tick()
            self.fake.pass_time(seconds)

    def open(self, *tasks):
        for task in tasks:
            self.broker.open_task(task, "python")
        self.broker.tick()

    def lease(self, task):
        return self.broker.task(task)["lease"]

    def until(self, test, limit=400):
        for _ in range(limit):
            if test():
                return
            self.step()
        self.fail("condition was not reached")

    def ended(self, *jobs):
        return all(self.broker.job(job)["state"] not in ("queued", "starting", "running") for job in jobs)

    def test_light_job(self):
        self.open("a")
        job = self.broker.submit("a", "1", ["0.2"])
        self.until(lambda: self.ended(job))
        self.assertEqual(self.broker.job(job)["state"], "done")
        self.assertEqual(self.broker.job(job)["output"], "out")
        self.step()
        self.assertEqual(self.lease("a"), "idle")

    def test_long_job_is_paused_then_resumed_without_restart(self):
        self.open("a", "b")
        first, second = self.broker.submit("a", "1", ["3"]), self.broker.submit("b", "1", ["3"])
        self.until(lambda: {self.lease("a"), self.lease("b")} == {"heavy", "wait_heavy"})
        self.step()
        waiting = "a" if self.lease("a") == "wait_heavy" else "b"
        self.assertTrue(self.fake.boxes[waiting]["paused"])
        self.until(lambda: self.ended(first, second))
        self.assertEqual([len(box["starts"]) for box in self.fake.boxes.values()], [1, 1])
        self.assertGreater(self.broker.task(waiting)["queue_seconds"], 0.5)

    def test_idle_cpus_open_extra_heavy_slots_one_per_reading(self):
        self.cfg["lanes"]["heavy_slots_max"] = 2
        share, ticks = [0.5], dict(busy=0.0, total=0.0)

        def cpu(_):
            passed = self.clock.now * 100 - ticks["total"]
            ticks["busy"] += share[0] * passed
            ticks["total"] += passed
            return dict(ticks)
        self.broker.cpu = cpu
        self.open("a", "b", "c")
        self.broker.capacity = 1e6
        for task in "abc":
            self.broker.submit(task, "1", ["30"], cpus=2)

        def heavy():
            return self.broker.status()["leases"].get("heavy", 0)
        self.step()
        self.assertEqual(heavy(), 1)
        self.step(times=25)
        self.assertEqual(heavy(), 2)
        self.assertGreater(self.broker.status()["queue"]["oldest"], 0)
        share[0] = 1.0  # Extra slots close as their turns end; the guaranteed one stays in use.
        self.until(lambda: heavy() == 1)
        self.step(times=30)
        self.assertEqual(heavy(), 1)

    def test_calls_for_a_paused_task_are_held(self):
        self.open("a", "b")
        self.broker.submit("a", "1", ["30"])
        self.until(lambda: self.lease("a") == "heavy")
        long = self.broker.submit("b", "1", ["1.5"])
        self.until(lambda: self.lease("b") == "wait_heavy")
        side = self.broker.submit("b", "2", ["0.1"])
        self.step(times=3)
        self.assertEqual(self.broker.job(side)["state"], "queued")
        self.until(lambda: self.ended(long, side))
        self.assertEqual(self.broker.job(side)["state"], "done")

    def test_background_process_keeps_the_lease(self):
        self.open("a")
        job = self.broker.submit("a", "1", ["0.1"])
        self.step()
        self.fake.boxes["a"]["extra"] = 1
        self.until(lambda: self.ended(job))
        self.step(times=3)
        self.assertEqual(self.lease("a"), "light")
        self.fake.boxes["a"]["extra"] = 0
        self.step()
        self.broker.tick()
        self.assertEqual(self.lease("a"), "idle")

    def test_heavy_turns_rotate(self):
        self.open("a", "b")
        jobs = [self.broker.submit(task, "1", ["8"], cpus=2) for task in "ab"]
        seen = []
        for _ in range(200):
            self.step()
            running = [task for task in "ab" if self.lease(task) == "heavy"]
            self.assertLessEqual(len(running), 1)
            if running and seen[-1:] != running:
                seen += running
        self.assertGreaterEqual(len(seen), 5)
        self.assertTrue(self.ended(*jobs))
        for task in "ab":
            self.assertEqual(len(self.fake.boxes[task]["starts"]), 1)

    def test_clocks_stop_only_when_waiting_without_model_or_process(self):
        self.open("a", "b")
        self.broker.submit("a", "1", ["1000"], cpus=2)
        self.cfg["lanes"]["heavy_turn_seconds"] = 1e9
        self.until(lambda: self.lease("a") == "heavy")
        self.broker.submit("b", "1", ["1"], cpus=2)
        self.step()
        before = self.broker.task("b")["queue_seconds"]
        self.clock.now += 10
        self.assertAlmostEqual(self.broker.task("b")["queue_seconds"] - before, 10)
        self.broker.model("b", True)
        self.clock.now += 7
        self.broker.model("b", False)
        self.clock.now += 5
        out = self.broker.task("b")
        self.assertAlmostEqual(out["queue_seconds"] - before, 15)
        self.assertAlmostEqual(out["total_seconds"], out["queue_seconds"] + out["solve_seconds"])
        self.assertEqual(self.broker.task("a")["queue_seconds"], 0)

    def test_key_makes_submission_idempotent(self):
        self.open("a")
        job = self.broker.submit("a", "k", ["0.1"])
        self.assertEqual(self.broker.submit("a", "k", ["0.1"], background=True), job)
        sized = self.broker.submit("a", "m", ["0.1"], mem=50)
        self.assertEqual(self.broker.submit("a", "m", ["0.1"], mem=50.0), sized)
        with self.assertRaises(Refused) as error:
            self.broker.submit("a", "k", ["0.2"])
        self.assertEqual(error.exception.status, 409)

    def test_impossible_and_malformed_requests_are_refused(self):
        self.open("a")
        for options, status in ((dict(mem=4000), 422), (dict(cpus=3), 422), (dict(mem=True), 400),
                                (dict(cpus=float("nan")), 400), (dict(background=1), 400)):
            with self.subTest(options), self.assertRaises(Refused) as error:
                self.broker.submit("a", "x", ["1"], **options)
            self.assertEqual(error.exception.status, status)
        for argv in ([], "ls", ["a\0b"], [1]):
            with self.subTest(argv), self.assertRaises(Refused):
                self.broker.submit("a", "x", argv)
        for name in ("../a", "", "a/b", 3):
            with self.subTest(name), self.assertRaises(Refused):
                self.broker.open_task(name, "python")
        with self.assertRaises(Refused):
            self.broker.open_task("b", ["python"])

    def test_oom_is_reported_and_not_retried(self):
        self.open("a")
        job = self.broker.submit("a", "1", ["5"])
        self.step(times=2)
        self.fake.boxes["a"]["oom"] = 1
        self.fake.boxes["a"]["jobs"][job]["code"] = 137
        self.step(times=3)
        out = self.broker.job(job)
        self.assertEqual((out["state"], out["exit"]), ("failed", 137))
        self.assertIn("larger mem", out["reason"])
        self.assertEqual(self.fake.boxes["a"]["starts"], [job])

    def test_grown_workspace_fails_the_job_instead_of_waiting_forever(self):
        self.open("a")
        job = self.broker.submit("a", "1", ["1"], mem=380)
        self.fake.boxes["a"]["usage"] = 100
        self.step(times=2)
        self.assertEqual(self.broker.job(job)["state"], "failed")

    def test_low_host_memory_stops_admission_then_heavy_work(self):
        self.open("a", "b")
        heavy = self.broker.submit("a", "1", ["100"], cpus=2)
        self.step(times=2)
        self.host["available"] = 6000
        light = self.broker.submit("b", "1", ["0.1"])
        self.step(times=3)
        self.assertEqual((self.lease("a"), self.lease("b")), ("heavy", "wait_light"))
        with self.assertRaises(Refused):
            self.broker.open_task("c", "python")
        self.host["available"] = 3000
        self.step()
        self.assertEqual(self.broker.job(heavy)["state"], "resource_killed")
        self.assertEqual(self.broker.job(light)["state"], "queued")
        self.host["available"] = 1e6
        self.until(lambda: self.ended(light))

    def test_pressure_stall_stops_admission(self):
        self.open("a")
        self.host["psi"] = 90.0
        self.broker.submit("a", "1", ["0.1"])
        self.step(times=3)
        self.assertEqual(self.lease("a"), "wait_light")

    def test_paused_work_that_fills_ram_is_given_up(self):
        self.open("a", "b")
        for task in "ab":
            self.broker.submit(task, "1", ["100"])
        self.step(times=2)
        for task in "ab":
            self.fake.boxes[task]["usage"] = 180
        kill = self.fake.kill

        def free(task, job=None):
            kill(task, job)
            self.fake.boxes[task]["usage"] = 1
        self.fake.kill = free
        self.until(lambda: "heavy" in (self.lease("a"), self.lease("b")), 100)
        self.assertEqual(sorted(self.broker.job(job)["state"] for job in (1, 2)), ["resource_killed", "running"])

    def test_new_arrivals_do_not_postpone_stall_relief(self):
        self.open("a", "b")
        for task in "ab":
            self.broker.submit(task, "1", ["100"])
        self.step(times=2)
        for task in "ab":
            self.fake.boxes[task]["usage"] = 250
        self.until(lambda: {self.lease("a"), self.lease("b")} == {"wait_heavy"})
        for number in range(60):
            self.broker.model("a", bool(number % 2))
            self.store_touch("b")
            self.step()
        self.assertIn("resource_killed", [self.broker.job(job)["state"] for job in (1, 2)])

    def test_slow_runtime_is_not_a_stall(self):
        """Each round may outlast the stall limit. Work that was admitted in between shows progress."""
        self.open(*"abcdefgh")
        jobs = [self.broker.submit(task, "1", ["0.1"]) for task in "abcdefgh"]
        self.step(self.cfg["memory"]["stall_seconds"] + 1, times=12)
        self.assertEqual({self.broker.job(job)["state"] for job in jobs}, {"done"})

    def store_touch(self, task):
        """Stand in for a task that keeps joining the queue."""
        self.stores[-1].set("tasks", task, since=self.clock.now)

    def test_failed_cleanup_is_repeated(self):
        self.open("a", "b")
        forget, remove = self.fake.forget, self.fake.remove

        def fail(*_):
            raise BackendError("busy")
        self.fake.forget, self.fake.remove = fail, fail
        job = self.broker.submit("a", "1", ["0.1"])
        self.until(lambda: self.ended(job))
        seen = []
        self.fake.forget = lambda task, job: (seen.append(job), forget(task, job))
        self.step(times=2)
        self.assertEqual(seen, [job])
        self.fake.boxes["b"]["paused"] = True
        self.broker._lost("b", "test")
        self.step()
        self.assertIn("b", self.fake.boxes)
        self.fake.remove = remove
        self.step()
        self.assertNotIn("b", self.fake.boxes)

    def test_idle_container_is_charged_for_what_it_holds(self):
        self.open("a")
        self.assertEqual(self.broker.task("a")["memory_mib"], 1)

    def test_cancel_in_every_state(self):
        self.open("a", "b")
        self.broker.submit("a", "1", ["100"], cpus=2)
        self.cfg["lanes"]["heavy_turn_seconds"] = 1e9
        self.until(lambda: self.lease("a") == "heavy")
        queued = self.broker.submit("b", "1", ["1"], cpus=2)
        self.step()
        self.broker.cancel(queued)
        self.step(times=2)
        self.assertEqual((self.broker.job(queued)["state"], self.lease("b")), ("cancelled", "idle"))
        paused = self.broker.submit("b", "2", ["100"])
        self.until(lambda: self.fake.boxes["b"]["paused"])
        self.broker.cancel(paused)
        self.step(times=3)
        self.assertEqual((self.broker.job(paused)["state"], self.lease("b")), ("cancelled", "idle"))
        self.assertEqual(self.lease("a"), "heavy")

    def test_cancel_leaves_other_jobs_alone(self):
        self.open("a")
        one, two = self.broker.submit("a", "1", ["1"]), self.broker.submit("a", "2", ["1"])
        self.step(times=2)
        self.broker.cancel(one)
        self.until(lambda: self.ended(one, two))
        self.assertEqual([self.broker.job(job)["state"] for job in (one, two)], ["cancelled", "done"])

    def test_lost_container_is_an_infrastructure_error(self):
        self.open("a")
        job = self.broker.submit("a", "1", ["5"])
        self.step(times=2)
        del self.fake.boxes["a"]
        self.step()
        self.assertEqual(self.broker.task("a")["state"], "infrastructure")
        self.assertEqual(self.broker.job(job)["state"], "unknown")

    def test_container_that_cannot_be_created_ends_the_task(self):
        def fail(*_):
            raise Gone("no such image")
        self.fake.create = fail
        self.broker.open_task("a", "python")
        self.step(times=self.cfg["service"]["backend_errors"])
        self.assertEqual(self.broker.task("a")["state"], "infrastructure")

    def test_one_broken_container_does_not_stop_the_others(self):
        self.open("a", "b")
        limit = self.fake.limit
        for number, (task, error) in enumerate((("a", BackendError("boom")), ("c", ValueError("unreadable answer")))):
            self.open(task)

            def fail(name, *args, task=task, error=error):
                if name == task:
                    raise error
                limit(name, *args)
            self.fake.limit = fail
            self.broker.submit(task, "1", ["0.1"])
            job = self.broker.submit("b", str(number), ["0.1"])
            self.until(lambda: self.ended(job))
            self.assertEqual(self.broker.job(job)["state"], "done")
            self.until(lambda: self.broker.task(task)["state"] == "infrastructure")

    def test_scheduler_survives_a_failed_tick(self):
        stop, calls = threading.Event(), []

        def tick():
            calls.append(1)
            if len(calls) == 1:
                raise ValueError
            stop.set()
        self.broker.tick = tick
        self.broker.serve(stop)
        self.assertEqual(len(calls), 2)

    def test_no_job_starts_after_finish(self):
        self.open("a")
        self.broker.submit("a", "1", ["1"])
        self.broker.tick()
        observe = self.broker._observe
        self.broker._observe = lambda task: (observe(task), self.stores[-1].set("tasks", task, state="closing"))
        self.broker.tick()
        self.assertEqual((self.lease("a"), self.fake.boxes["a"]["starts"]), ("light", []))

    def serve(self):
        """Run the broker with its real threads."""
        stop = threading.Event()
        thread = threading.Thread(target=self.broker.serve, args=(stop,))
        thread.start()
        self.addCleanup(thread.join, 10)
        self.addCleanup(stop.set)

    def soon(self, test):
        end = time.monotonic() + 5
        while not test():
            self.assertLess(time.monotonic(), end, "condition was not reached")
            self.fake.pass_time(0.01)
            time.sleep(0.005)

    def test_slow_container_does_not_hold_up_the_others(self):
        self.open("a", "b")
        remove, entered, release = self.fake.remove, threading.Event(), threading.Event()

        def slow(task):
            if task == "a":
                entered.set()
                release.wait(10)
            remove(task)
        self.fake.remove = slow
        self.serve()
        self.addCleanup(release.set)
        self.broker.finish("a")
        self.assertTrue(entered.wait(5))
        jobs = [self.broker.submit("b", str(number), ["0.01"]) for number in range(3)]
        self.soon(lambda: self.ended(*jobs))
        self.assertEqual(self.broker.task("a")["state"], "closing")
        release.set()
        self.soon(lambda: self.broker.task("a")["state"] == "closed")

    def test_each_container_has_one_worker_and_slots_hold_under_threads(self):
        tasks, inside, faults = "abcdef", {}, []

        def watch(name):
            call = getattr(self.fake, name)

            def run(task, *args):
                if inside.setdefault(task, threading.get_ident()) != threading.get_ident():
                    faults.append((name, task))
                time.sleep(0.002)
                try:
                    return call(task, *args)
                finally:
                    inside.pop(task, None)
                    running = [box for box in list(self.fake.boxes.values()) if not box["paused"] and box["limit"] > 150
                               and any(job["code"] is None for job in list(box["jobs"].values()))]
                    if len(running) > self.cfg["lanes"]["heavy_slots"]:
                        faults.append("heavy slots")
            setattr(self.fake, name, run)
        for name in ("create", "remove", "freeze", "limit", "start", "output", "forget"):
            watch(name)
        self.serve()
        for task in tasks:
            self.broker.open_task(task, "python")
        jobs = [self.broker.submit(task, str(number), ["1"], cpus=2) for task in tasks for number in range(2)]
        self.soon(lambda: self.ended(*jobs))
        self.assertEqual(({self.broker.job(job)["state"] for job in jobs}, faults), ({"done"}, []))
        self.assertEqual([len(box["starts"]) for box in self.fake.boxes.values()], [2] * len(tasks))

    def test_late_worker_leaves_an_ended_task_alone(self):
        self.open("a")
        self.broker._lost("a", "test")
        self.broker._work("a", self.broker._guard, self.broker._step)
        self.assertEqual(self.broker.task("a")["state"], "infrastructure")

    def test_store_failure_releases_the_task(self):
        self.open("a")
        mark = self.broker._mark

        def fail(task):
            raise sqlite3.OperationalError("disk I/O error")
        self.broker._mark = fail
        self.broker.submit("a", "1", ["0.1"])
        self.broker.tick()
        self.assertEqual(self.broker.busy, set())
        self.broker._mark = mark
        self.until(lambda: self.ended(1))

    def test_nothing_is_admitted_beside_unpaused_closing_work(self):
        self.open("a", "b")
        job = self.broker.submit("b", "1", ["1"], cpus=2)
        self.broker.tick()
        self.stores[-1].set("tasks", "a", state="closing", lease="wait_heavy", applied=0, procs=1)
        self.broker._schedule()
        self.assertEqual(self.lease("b"), "wait_heavy")
        self.until(lambda: self.ended(job))

    def test_closing_task_keeps_its_share_until_its_container_is_gone(self):
        self.open("a", "b")
        self.broker.submit("a", "1", ["100"], cpus=2)
        self.until(lambda: self.lease("a") == "heavy")
        remove = self.fake.remove

        def fail(task):
            raise BackendError("busy")
        self.fake.remove = fail
        self.broker.finish("a")
        self.broker.submit("b", "1", ["1"], cpus=2)
        self.step()
        self.assertEqual(self.lease("b"), "wait_heavy")
        self.fake.remove = remove
        self.step()
        self.assertEqual(self.lease("b"), "heavy")

    def test_finish_removes_the_container(self):
        self.open("a")
        job = self.broker.submit("a", "1", ["100"])
        self.step(times=2)
        self.broker.finish("a")
        self.step()
        self.assertEqual((self.broker.task("a")["state"], self.fake.boxes), ("closed", {}))
        self.assertEqual(self.broker.job(job)["state"], "cancelled")
        with self.assertRaises(Refused):
            self.broker.open_task("a", "python")

    def test_recovery_removes_orphans_and_restores_the_lease(self):
        self.open("a", "b")
        self.broker.submit("a", "1", ["100"], cpus=2)
        self.until(lambda: self.lease("a") == "heavy")
        self.broker.submit("b", "1", ["100"])
        self.until(lambda: self.fake.boxes["b"]["paused"])
        self.fake.boxes["orphan"] = {}
        self.fake.boxes["b"]["paused"] = False  # The container runtime changed while the broker was away.
        self.boot()
        self.step()
        self.assertTrue(self.fake.boxes["b"]["paused"])
        self.assertNotIn("orphan", self.fake.boxes)

    def scenario(self):
        """Light, promoted, declared-heavy and cancelled work. Return how many container calls it took."""
        for task in "abc":
            self.broker.open_task(task, "python")
        done = [self.broker.submit("a", "1", ["0.1"]), self.broker.submit("a", "2", ["1.5"]),
                self.broker.submit("b", "1", ["3"], cpus=2)]
        gone = self.broker.submit("c", "1", ["500"])
        for _ in range(400):
            self.step()
            if self.broker.task("c")["cpu_seconds"] > 0.3:
                self.broker.cancel(gone)
            if self.ended(*done, gone):
                break
        for task in "abc":
            self.broker.finish(task)
        self.step(times=2)
        return done, gone

    def test_broker_death_at_every_container_call(self):
        self.scenario()
        calls = len(self.fake.log)
        self.assertGreater(calls, 25)
        for number in range(1, calls + 1):
            for side in ("before", "after"):
                with self.subTest(call=number, side=side), tempfile.TemporaryDirectory() as root:
                    self.root, self.clock = Path(root), Clock()
                    self.fake = Fake(self.clock)
                    self.fake.crash = number, side
                    starts = {}
                    start = self.fake.start

                    def count(task, job, argv, env, start=start, starts=starts):
                        fresh = job not in self.fake.box(task)["jobs"]
                        try:
                            return start(task, job, argv, env)
                        finally:
                            starts[job] = starts.get(job, 0) + (fresh and job in self.fake.box(task)["jobs"])
                    self.fake.start = count
                    self.boot()
                    try:
                        done, gone = self.scenario()
                    except Crash:
                        self.boot()
                        done, gone = self.scenario_again()
                    self.assertEqual([self.broker.job(job)["state"] for job in done], ["done"] * 3)
                    self.assertEqual(self.broker.job(gone)["state"], "cancelled")
                    self.assertEqual({starts.get(job) for job in done}, {1})
                    self.assertEqual([self.broker.task(task)["state"] for task in "abc"], ["closed"] * 3)
                    self.assertEqual(self.fake.boxes, {})

    def scenario_again(self):
        """The client repeats its requests by key after losing the connection."""
        done = [1, 2, 3]
        for _ in range(400):
            if self.ended(*done, 4):
                break
            self.step()
            self.broker.cancel(4)
        for task in "abc":
            self.broker.finish(task)
        self.step(times=2)
        return done, 4


class PolicyTests(unittest.TestCase):
    def admit(self, *leases, now=100, capacity=1000, light=2, heavy=2, starve=60):
        return policy.admit(leases, now, capacity, light, heavy, starve)

    def test_light_lane_is_never_blocked_by_heavy_ram(self):
        self.assertEqual(self.admit(Lease("h", "heavy", 900, 100, 900), Lease("l", "wait_light")), [("l", "light")])

    def test_queue_time_keeps_lanes_apart(self):
        light = [("light", 100, 100)] * 50
        self.assertEqual(policy.queue([], 200), dict(p95=0, oldest=0))
        self.assertEqual(policy.queue(light + [("heavy", 100, 130), ("heavy", 190, None)], 200), dict(p95=30, oldest=10))
        self.assertEqual(policy.percentile(range(1, 101), 0.95), 95)

    def test_extra_heavy_slots_follow_idle_cpus(self):
        for running, spare, slots in ((0, True, 2), (2, True, 3), (4, True, 4), (4, False, 2)):
            self.assertEqual(policy.heavy_slots(running, 2, 4, spare), slots)

    def test_slots_and_order(self):
        waiting = [Lease(str(n), "wait_light", since=n) for n in (3, 1, 2)]
        self.assertEqual(self.admit(*waiting), [("1", "light"), ("2", "light")])

    def test_ram_is_reserved_before_start(self):
        out = self.admit(Lease("a", "wait_heavy", 100, mem=500, since=1), Lease("b", "wait_heavy", 100, mem=500, since=2))
        self.assertEqual(out, [("a", "heavy")])

    def test_small_job_passes_a_large_one_until_it_starves(self):
        jobs = [Lease("r", "heavy", 0, 0, 500, 90), Lease("big", "wait_heavy", mem=800, since=50),
                Lease("small", "wait_heavy", mem=100, since=60)]
        self.assertEqual(self.admit(*jobs), [("small", "heavy")])
        self.assertEqual(self.admit(*jobs, now=110), [])

    def test_preemption_needs_a_waiter_that_would_fit(self):
        running = Lease("r", "heavy", 400, 0, 600, 0)
        def pick(mem, now=100):
            return policy.preempt([running, Lease("w", "wait_heavy", mem=mem, since=50)], now, 1000, 1, 60)
        self.assertEqual(pick(600), "r")
        self.assertIsNone(pick(601))      # The paused job still holds 400 MiB.
        self.assertIsNone(pick(600, 59))  # Its turn is not over.
        self.assertIsNone(policy.preempt([running], 100, 1000, 1, 60))

    def test_stall_gives_up_work_whose_ram_can_be_freed(self):
        never_ran = [Lease("l", "wait_light", 900), Lease("q", "wait_heavy", 800, mem=500)]
        self.assertEqual(policy.stalled([*never_ran, Lease("p", "wait_heavy", 100, 10, 500)]), "p")
        self.assertEqual(policy.stalled(never_ran), "l")
        self.assertIsNone(policy.stalled([*never_ran, Lease("r", "light")]))

    def test_free_slot_needs_no_preemption(self):
        leases = [Lease("r", "heavy", 0, 0, 100, 0), Lease("w", "wait_heavy", mem=100, since=50)]
        self.assertIsNone(policy.preempt(leases, 100, 1000, 2, 60))


class ConfigTests(unittest.TestCase):
    def test_strict(self):
        def change(section, name, value):
            cfg = copy.deepcopy(CFG)
            cfg[section][name] = value
            return cfg
        bad = [change("lanes", "light_slots", 0), change("lanes", "light_slots", True), change("lanes", "extra", 1),
               change("container", "user", "0:0"), change("container", "user", "root"), change("container", "cpuset", ""),
               change("container", "cpuset", "5-3"), change("container", "slice", "../x"),
               change("container", "tmpfs_mib", {"/a/../b": 1}), change("container", "tmpfs_mib", {"/agentq": 1}),
               change("memory", "budget_mib", 200), change("memory", "task_reserve_mib", 300),
               change("memory", "kill_available_mib", 9000), change("memory", "stall_seconds", float("nan")),
               {key: value for key, value in CFG.items() if key != "service"}]
        for cfg in bad:
            with self.subTest(json.dumps(cfg)[:80]), self.assertRaises(ValueError):
                config.check(cfg)
        config.check(change("memory", "stop_psi_some_avg10", None))


class CgroupV1Tests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root, self.group = Path(temp.name), V1.__new__(V1)
        self.group.path = {name: root for name in ("memory", "cpu", "cpuacct", "freezer")}
        for name, text in {"cpuacct.usage": "2500000000", "memory.usage_in_bytes": "1000", "cgroup.procs": "7\n9\n",
                           "memory.max_usage_in_bytes": "2000", "memory.limit_in_bytes": "100",
                           "memory.memsw.limit_in_bytes": "100",
                           "memory.stat": "total_active_file 200\ntotal_inactive_file 300\n",
                           "memory.oom_control": "oom_kill_disable 0\nunder_oom 0\noom_kill 3\n"}.items():
            (root / name).write_text(text)
        self.root = root

    def test_read(self):
        self.assertEqual(self.group.read(), (2.5, 500, 2000, 3, ["7", "9"]))

    def test_limit_order_keeps_ram_below_ram_plus_swap(self):
        for size, order in ((500, ["memsw.limit", "limit"]), (50, ["limit", "memsw.limit"])):
            seen, write = [], Path.write_text

            def record(path, text, write=write, seen=seen):
                seen.append(path.name)
                return write(path, text)
            with unittest.mock.patch.object(Path, "write_text", record):
                self.group.limit(size, 1.5, 64)
            self.assertEqual(seen[:2], [f"memory.{name}_in_bytes" for name in order])
        self.assertEqual((self.root / "cpu.cfs_quota_us").read_text(), "150000")

    def test_freeze_waits_until_every_process_has_stopped(self):
        state, late = self.root / "freezer.state", ["FREEZING\n"] * 3
        state.write_text("THAWED\n")
        read = Path.read_text
        with unittest.mock.patch.object(Path, "read_text", lambda path: late.pop() if late else read(path)):
            self.group.freeze(True)
        self.assertEqual((late, state.read_text()), ([], "FROZEN"))
        self.group.freeze(False)
        self.assertEqual(state.read_text(), "THAWED")
        with unittest.mock.patch("agentq.docker.time.monotonic", side_effect=[0, 6]):
            with self.assertRaises(BackendError):
                self.group.freeze(True)

    def test_removal_forgets_the_old_cgroup(self):
        (self.root / "freezer.state").write_text("FROZEN")
        docker = Docker({}, "probe")
        docker.version = V1
        docker.call = lambda *_, **__: dict(State=dict(Running=True, Pid=1))
        with unittest.mock.patch.object(V1, "__init__", lambda group, pid: setattr(group, "path", self.group.path)):
            docker.freeze("a", False)
            docker.remove("a")
        self.assertEqual((docker.cgroups, (self.root / "freezer.state").read_text()), ({}, "THAWED"))


if __name__ == "__main__":
    unittest.main()

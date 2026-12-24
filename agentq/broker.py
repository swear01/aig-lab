"""The scheduler. One thread grants leases; each task has at most one worker, which alone touches its container.

API threads only record requests. A slow container operation therefore delays its own task and no other.
"""

from concurrent.futures import ThreadPoolExecutor
import json
import logging
import re
import sqlite3
import threading
import time
import uuid

from . import config, policy
from .docker import BackendError, Gone, cpu_time, host

OPEN = ("creating", "open")
LIVE = ("queued", "starting", "running")
log = logging.getLogger("agentq")


class Refused(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Broker:
    def __init__(self, cfg, store, backend, root, clock=time.time, probe=host, cpu=cpu_time):
        self.cfg, self.store, self.root, self.clock, self.probe, self.cpu = cfg, store, root, clock, probe, cpu
        self.changed, self.wake = threading.Condition(), threading.Event()  # For waiting callers and for the scheduler.
        self.run = lambda work, *args: work(*args)  # serve() replaces this with a thread pool.
        self.busy = set()  # Tasks with a worker. The scheduler leaves their leases alone.
        self.relief = None  # The task whose work is being stopped.
        self.errors = {}  # Consecutive failures of each task.
        self.stuck = None  # Since when work waits while nothing runs.
        self.leftover = set()  # Closed tasks whose container could not be removed yet.
        self.capacity = config.heavy_room(cfg)
        self.memory = dict(available=0.0, psi=None, disk=0.0)  # Closed until the first probe.
        self.cpu_seen, self.spare = None, False  # The last CPU reading, and whether CPUs were idle since the one before.
        self.instance = store.meta("instance", uuid.uuid4().hex[:8])
        self.backend = backend(cfg, self.instance)

    # Requests

    def open_task(self, task, image):
        if not isinstance(task, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", task):
            raise Refused(400, "id must be 1-64 letters, digits, dots, dashes or underscores")
        if not isinstance(image, str) or image not in self.cfg["images"]:
            raise Refused(400, "image is not in the configuration")
        memory, service = self.cfg["memory"], self.cfg["service"]
        with self.store.lock:
            old = self.store.one("SELECT * FROM tasks WHERE id=?", task)
            if old:
                if old["image"] != image or old["state"] not in OPEN:
                    raise Refused(409, "task id was already used")
                return self.task(task)
            rows = self._rows("creating", "open", "closing")
            resident = memory["task_reserve_mib"]
            left = policy.room([self._lease(row) for row in rows], self.capacity)
            left -= sum(resident for row in rows if row["state"] == "creating")
            blocked = ("task limit reached" if len(rows) >= service["tasks"] else
                       "RAM budget is full" if left < resident else
                       "host RAM is low" if self._pressed() else
                       "disk is low" if self.memory["disk"] < service["min_free_disk_mib"] else None)
            if blocked:
                raise Refused(503, blocked)
            now = self.clock()
            self.store.run("INSERT INTO tasks(id, image, state, opened, clock, since) VALUES(?, ?, 'creating', ?, ?, ?)",
                           task, image, now, now, now)
        self._notify()
        return self.task(task)

    def submit(self, task, key, argv, cpus=None, mem=None, background=False):
        if not isinstance(key, str) or not 0 < len(key) <= 128:
            raise Refused(400, "key must be a string of 1-128 characters")
        if not isinstance(argv, list) or not argv or any(not isinstance(a, str) or "\0" in a for a in argv):
            raise Refused(400, "argv must be a list of strings")
        if not isinstance(background, bool):
            raise Refused(400, "background must be true or false")
        for name, value in (("cpus", cpus), ("mem", mem)):
            if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))
                                      or not 0 < value < float("inf")):
                raise Refused(400, f"{name} must be a positive number")
        cpus, mem = (None if value is None else float(value) for value in (cpus, mem))
        spec = json.dumps(dict(argv=argv, cpus=cpus, mem=mem))  # How the caller waits is not part of the job.
        with self.store.lock:
            row = self._open(task)
            old = self.store.one("SELECT * FROM jobs WHERE task=? AND key=?", task, key)
            if old:
                if old["spec"] != spec:
                    raise Refused(409, "key was already used for another job")
                return old["id"]
            if row["state"] not in OPEN:
                raise Refused(409, "task is closed")
            if cpus is not None and cpus > self.cfg["lanes"]["heavy_cpus_max"]:
                raise Refused(422, f"cpus exceeds the limit of {self.cfg['lanes']['heavy_cpus_max']}")
            if mem is not None and mem > self.capacity - row["usage"]:
                raise Refused(422, f"mem exceeds the {int(self.capacity - row['usage'])} MiB this host can ever grant")
            job = self.store.run("INSERT INTO jobs(task, key, spec, mem, cpus, state, created) VALUES(?,?,?,?,?,'queued',?)",
                                 task, key, spec, mem, cpus, self.clock()).lastrowid
        self._notify()
        return job

    def wait(self, job, seconds):
        """Hold the caller until the job ends or the client's wait limit passes."""
        limit = min(seconds, self.cfg["service"]["wait_seconds"])
        end = time.monotonic() + limit
        with self.changed:
            while True:
                out = self.job(job)
                left = end - time.monotonic()
                if out["state"] not in LIVE or left <= 0:
                    return out
                self.changed.wait(left)

    def job(self, job):
        row = self.store.one("SELECT * FROM jobs WHERE id=?", job)
        if not row:
            raise Refused(404, "no such job")
        out = {name: row[name] for name in ("id", "task", "key", "state", "reason", "exit", "created", "started", "ended")}
        out["output"] = None if row["output"] is None else row["output"].decode(errors="replace")
        out["truncated"] = bool(row["truncated"])
        if row["state"] in LIVE:
            out["lease"] = self.store.one("SELECT lease FROM tasks WHERE id=?", row["task"])[0]
        return out

    def cancel(self, job):
        if self.job(job)["state"] in LIVE:
            self.store.set("jobs", job, cancel=1)
            self._notify()
        return self.job(job)

    def model(self, task, active):
        """The runner reports when a model request starts and ends; that time is never queue time."""
        if not isinstance(active, bool):
            raise Refused(400, "active must be true or false")
        with self.store.lock:
            self._advance(self._open(task), self.clock())
            self.store.set("tasks", task, model=int(active))
        return self.task(task)

    def finish(self, task):
        with self.store.lock:
            if self._open(task)["state"] in OPEN:
                self.store.set("tasks", task, state="closing", reason="finished")
        self._notify()
        with self.changed:
            self.changed.wait_for(lambda: self.task(task)["state"] != "closing", self.cfg["service"]["wait_seconds"])
        return self.task(task)

    def task(self, task):
        row = self._open(task)
        end = row["closed"] or self.clock()
        total, queued = end - row["opened"], row["queued"]
        if not row["closed"] and self._queueing(row):
            queued += max(0, end - row["clock"])
        out = {name: row[name] for name in ("id", "image", "state", "reason", "lease", "opened", "closed")}
        waits = self.store.all("SELECT lane, start, end, outcome FROM waits WHERE task=? ORDER BY start", task)
        return out | dict(total_seconds=total, queue_seconds=queued, solve_seconds=total - queued,
                          cpu_seconds=row["cpu"], memory_mib=row["usage"], peak_mib=row["peak"],
                          oom_kills=row["oom"], waits=[dict(wait) for wait in waits])

    def status(self, window=0):
        """The present state, with the queue times of waits that were open during the last `window` seconds."""
        with self.store.lock:
            leases = self._leases()
            jobs = dict(self.store.all("SELECT state, count(*) FROM jobs GROUP BY state"))
            now = self.clock()
            waits = self.store.all("SELECT lane, start, end FROM waits WHERE end IS NULL OR end >= ?", now - window)
        count = {}
        for lease in leases:
            count[lease.state] = count.get(lease.state, 0) + 1
        return dict(instance=self.instance, tasks=len(leases), leases=count, jobs=jobs, host=self.memory,
                    cpu=self.cpu(self.cfg["container"]["cpuset"]), queue=policy.queue(waits, now),
                    free_mib=policy.room(leases, self.capacity), admitting=not self._pressed())

    # Scheduling

    def recover(self):
        """Reattach to containers left by an earlier broker and drop the ones no open task owns."""
        rows = {row["id"] for row in self.store.all("SELECT id FROM tasks WHERE state IN ('creating', 'open', 'closing')")}
        for task in self.backend.names() - rows:
            self.backend.remove(task)
        self.store.run("UPDATE tasks SET applied=0 WHERE state='open'")

    def serve(self, stop):
        with ThreadPoolExecutor(self.cfg["service"]["tasks"]) as pool:
            self.run = pool.submit
            while not stop.is_set():
                self.wake.clear()
                try:
                    self.tick()
                except Exception:
                    log.exception("scheduler tick failed")
                if not stop.is_set():
                    self.wake.wait(self.cfg["service"]["tick_seconds"])

    def tick(self):
        self.memory = self.probe(self.root)
        self._measure()
        self._relieve()
        self._schedule()
        for task in list(self.leftover):
            self._send(task, self._discard)
        for row in self._rows("creating", "open", "closing"):
            if row["state"] != "open" or row["lease"] != "idle" or self._jobs(row["id"], "queued"):
                self._send(row["id"], self._guard, self._step)  # An idle task without jobs cannot change.

    def _measure(self):
        """Look once a second whether the container CPUs have time to spare."""
        now, last = self.clock(), self.cpu_seen
        if last and 0 <= now - last[0] < 1:
            return
        seen = self.cpu(self.cfg["container"]["cpuset"])
        self.cpu_seen = now, seen
        if last and seen["total"] > last[1]["total"]:
            busy = (seen["busy"] - last[1]["busy"]) / (seen["total"] - last[1]["total"])
            self.spare = busy < self.cfg["lanes"]["heavy_cpu_busy"]

    def _send(self, task, work, *args):
        """Give a task to a worker unless it has one."""
        if task not in self.busy:
            self.busy.add(task)
            self.run(self._work, task, work, *args)

    def _work(self, task, work, *args):
        try:
            before = self._mark(task)
            work(task, *args)
            if self._mark(task) != before:
                self.wake.set()  # Only progress wakes the scheduler, so that idle polling keeps its pace.
        except Exception:
            log.exception("%s: worker failed", task)
        finally:
            if self.relief == task:
                self.relief = None
            self.busy.discard(task)
            with self.changed:
                self.changed.notify_all()

    def _mark(self, task):
        return tuple(self.store.one("SELECT state, lease FROM tasks WHERE id=?", task) or ())

    def _step(self, task):
        state = self._open(task)["state"]  # An earlier worker may have ended the task since this round began.
        if state in ("creating", "closing"):
            self._lifecycle(task)
        elif state == "open":
            self._observe(task)
            self._apply(task)

    def _lifecycle(self, task):
        row, now = self._open(task), self.clock()
        if row["state"] == "creating":
            self.backend.create(task, row["image"], self.cfg["memory"]["task_reserve_mib"])
            self._sample(task)
            self.store.run("UPDATE tasks SET state='open' WHERE id=? AND state='creating'", task)
            return
        try:
            self._sample(task)
        except BackendError:
            pass
        self.backend.remove(task)
        with self.store.lock:
            self._advance(self._open(task), now)
            self._close(task, "closed", row["reason"], "cancelled", now)

    def _observe(self, task):
        """Read usage, collect finished jobs, and release or promote the lease."""
        self._sample(task)
        row = self._open(task)
        if row["lease"] == "wait_heavy" and row["procs"] == 0:
            # Everything ended just before the freeze, so no slot is needed to read the results.
            if self._jobs(task, "running"):
                self.backend.freeze(task, False)
                self._collect(task)
        elif row["lease"] in policy.RUNNING and row["applied"]:
            self._collect(task)
        self._cancel(task)
        with self.store.lock:
            self._settle(self._open(task))

    def _settle(self, row):
        lanes, task = self.cfg["lanes"], row["id"]
        most = self.capacity - row["usage"]
        for job in self._jobs(task, "queued"):
            if (job["mem"] or 0) > most:
                self._end(job, "failed", f"the workspace grew: at most {int(max(0, most))} MiB can be granted now")
        queued, busy = self._jobs(task, "queued"), self._jobs(task, "starting", "running")
        if row["lease"] == "idle":
            if queued:
                self._queue(row, queued)
        elif not busy and row["procs"] == 0:
            if row["lease"] in policy.RUNNING:
                if row["applied"] or not queued:  # Keep a grant that has not reached the container yet.
                    self._move(row, "idle")
            elif not queued:
                self._move(row, "idle", outcome="empty")
        elif row["lease"] == "light" and row["applied"]:
            grown = row["usage"] - row["base"] >= lanes["light_mem_fraction"] * lanes["light_mem_mib"]
            if grown or row["cpu"] - row["mark"] >= lanes["light_cpu_seconds"] or self._heavy(queued):
                self._queue(row, queued + busy, heavy=True)
        elif row["lease"] == "heavy" and any((job["mem"] or 0) > row["mem"] or (job["cpus"] or 0) > row["cpus"]
                                             for job in queued):
            self._queue(row, queued + busy, heavy=True)

    def _collect(self, task):
        for job in self._jobs(task, "running"):  # _apply repeats a start that was interrupted.
            state, code = self.backend.poll(task, job["id"], job["run"])
            if state == "running":
                continue
            text, cut = self.backend.output(task, job["id"], self.cfg["service"]["output_bytes"]) \
                if state in ("done", "lost") else (b"", False)
            oom = self.backend.sample(task)["oom"] > job["oom"]
            values = dict(output=text, truncated=int(cut), exit=code)
            if oom and code != 0:
                self._end(job, "failed", "out of memory: submit again with a larger mem", **values)
            elif state == "done":
                self._end(job, "done", None, **values)
            else:
                self._end(job, "unknown", "the process vanished without an exit code", **values)
        self._sweep(task)

    def _sweep(self, task):
        """Free the results of ended jobs. An empty run marks them as swept, so a failed attempt is repeated."""
        for job in self.store.all("SELECT id FROM jobs WHERE task=? AND ended IS NOT NULL AND started IS NOT NULL "
                                  "AND run IS NOT ''", task):
            self.backend.forget(task, job["id"])
            self.store.set("jobs", job["id"], run="")

    def _cancel(self, task):
        jobs = [job for job in self._jobs(task, *LIVE) if job["cancel"]]
        if not jobs:
            return
        for job in jobs:
            if job["state"] == "queued":
                self._end(job, "cancelled", "cancelled")
        jobs = [job for job in jobs if job["state"] != "queued"]
        if jobs:
            self._thaw(task)
            self._until(lambda: [self.backend.kill(task, job["id"]) for job in jobs],
                        lambda: all(self.backend.poll(task, job["id"], job["run"])[0] != "running" for job in jobs))
            for job in jobs:
                self._end(job, "cancelled", "cancelled")
            self._sweep(task)

    def _thaw(self, task):
        """A frozen container accepts no command. _apply restores the state that the lease calls for."""
        self.store.set("tasks", task, applied=0)
        self.backend.freeze(task, False)

    @staticmethod
    def _until(action, done):
        end = time.monotonic() + 5
        while True:
            action()
            if done():
                return
            if time.monotonic() > end:
                raise BackendError("processes survived the kill")
            time.sleep(0.02)

    def _relieve(self):
        """Give up one piece of work when the host is short of RAM or paused work has filled the budget."""
        with self.store.lock:
            now, leases = self.clock(), self._leases()
            victim, why = None, "host RAM is nearly exhausted"
            if self.memory["available"] < self.cfg["memory"]["kill_available_mib"]:
                heavy = [lease for lease in leases if lease.state == "heavy" or lease.state == "wait_heavy" and lease.base]
                victim = max(heavy, key=lambda lease: lease.since).task if heavy else None
            stalled = None if self._pressed() else policy.stalled(leases)
            self.stuck = (self.stuck or now) if stalled else None
            if victim is None and stalled and now - self.stuck >= self.cfg["memory"]["stall_seconds"]:
                victim, why = stalled, "paused work filled the RAM budget"
            if not victim or self.relief or victim in self.busy or self._open(victim)["state"] != "open":
                return  # RAM that is already being freed counts before more work is stopped.
            self.relief, self.stuck = victim, None
        log.warning("stopping work of %s: %s", victim, why)
        self._send(victim, self._guard, lambda task: self._sacrifice(task, why))

    def _sacrifice(self, task, why):
        self._thaw(task)
        self._until(lambda: self.backend.kill(task), lambda: self.backend.sample(task)["procs"] == 0)
        self._sample(task)
        with self.store.lock:
            for job in self._jobs(task, *LIVE):
                self._end(job, "resource_killed", why)
            self._move(self._open(task), "idle", outcome="resource_killed")
        self._sweep(task)

    def _schedule(self):
        lanes, now = self.cfg["lanes"], self.clock()
        with self.store.lock:
            rows = {row["id"]: row for row in self._rows("open", "closing")}
            if self._pressed() or any(self._unpaused(row) for row in rows.values()):
                return  # Work that has lost its lease may still grow until it is paused.
            leases = self._leases()
            running = sum(lease.state == "heavy" for lease in leases)
            slots = policy.heavy_slots(running, lanes["heavy_slots"], lanes["heavy_slots_max"], self.spare)
            granted = policy.admit(leases, now, self.capacity, lanes["light_slots"], slots,
                                   lanes["starve_seconds"])
            for task, lane in granted:
                if task not in self.busy:  # Otherwise its slot is kept for the next round.
                    if lane == "heavy":
                        self.spare = False  # Measure its effect on the CPUs before another extra slot opens.
                    row = rows[task]
                    self._move(row, lane, outcome="granted", base=row["usage"], mark=row["cpu"])
            if granted:
                self.stuck = None  # Work moves again, even if it ends before the next look.
                return
            victim = policy.preempt(leases, now, self.capacity, slots, lanes["heavy_turn_seconds"])
            if victim and victim not in self.busy and rows[victim]["state"] == "open":
                self._move(rows[victim], "wait_heavy")

    def _unpaused(self, row):
        return row["lease"] == "wait_heavy" and not row["applied"] and (row["procs"] or self._jobs(row["id"], "running"))

    def _apply(self, task):
        """Make the container match its recorded lease, then start the jobs the lease covers."""
        row = self._open(task)
        if row["state"] != "open":
            return  # Finished since this tick began; the next one removes the container.
        lanes = self.cfg["lanes"]
        if self._unpaused(row):
            self.backend.freeze(task, True)
            self.store.set("tasks", task, applied=1)
        if row["lease"] not in policy.RUNNING:
            return
        if not row["applied"]:
            weight = lanes[f"{row['lease']}_weight"]
            self.backend.limit(task, row["base"] + row["mem"], row["cpus"], weight)
            self.backend.freeze(task, False)
            self.store.set("tasks", task, applied=1)
        for job in self._jobs(task, "queued", "starting"):
            if job["cancel"] or (job["mem"] or 0) > row["mem"] or (job["cpus"] or 0) > row["cpus"]:
                continue
            # Repeating an interrupted start is safe: the container runs each job id at most once.
            self.store.set("jobs", job["id"], state="starting", started=job["started"] or self.clock(),
                           oom=row["oom"] if job["oom"] is None else job["oom"])
            cores = str(max(1, int(row["cpus"])))
            env = dict(AGENTQ_JOB=job["id"], AGENTQ_CPUS=cores, OMP_NUM_THREADS=cores, OPENBLAS_NUM_THREADS=cores,
                       MKL_NUM_THREADS=cores, CMAKE_BUILD_PARALLEL_LEVEL=cores, MAKEFLAGS=f"-j{cores}")
            run = self.backend.start(task, job["id"], json.loads(job["spec"])["argv"], env)
            self.store.set("jobs", job["id"], state="running", run=run)

    # Helpers

    def _guard(self, task, action):
        """Contain one container's failure. Repeated failures end that task as an infrastructure error."""
        try:
            action(task)
            self.errors.pop(task, None)
        except sqlite3.Error:
            raise  # The store failed, not this container.
        except Exception as error:
            if isinstance(error, Gone) and self._open(task)["state"] == "open":
                return self._lost(task, f"container lost: {error}")
            self.errors[task] = self.errors.get(task, 0) + 1
            log.warning("%s: %r", task, error, exc_info=not isinstance(error, BackendError))
            if self.errors[task] >= self.cfg["service"]["backend_errors"]:
                self._lost(task, f"container runtime failed: {error}")

    def _lost(self, task, why):
        log.error("%s: %s", task, why)
        self.errors.pop(task, None)
        self._discard(task)
        now = self.clock()
        with self.store.lock:
            self._advance(self._open(task), now)
            self._close(task, "infrastructure", why, "unknown", now)

    def _discard(self, task):
        try:
            self.backend.remove(task)
            self.leftover.discard(task)
        except BackendError as error:
            self.leftover.add(task)
            log.error("%s: container was not removed: %s", task, error)

    def _close(self, task, state, reason, outcome, now):
        for job in self._jobs(task, *LIVE):
            self._end(job, "cancelled" if job["state"] == "queued" else outcome, reason)
        self.store.run("UPDATE waits SET end=?, outcome='closed' WHERE task=? AND end IS NULL", now, task)
        self.store.set("tasks", task, state=state, reason=reason, closed=now, lease="idle", usage=0, base=0, mem=0)

    def _sample(self, task):
        seen = self.backend.sample(task)
        row = self._open(task)
        self.store.set("tasks", task, cpu=max(row["cpu"], seen["cpu"]), usage=seen["usage"], oom=seen["oom"],
                       peak=max(row["peak"], seen["peak"]), procs=seen["procs"])

    def _queue(self, row, jobs, heavy=False):
        lanes = self.cfg["lanes"]
        if heavy or self._heavy(jobs):
            mem = max([lanes["heavy_mem_mib"]] + [job["mem"] or 0 for job in jobs])
            mem = min(mem, max(lanes["light_mem_mib"], self.capacity - row["usage"]))
            self._move(row, "wait_heavy", mem=mem, cpus=max([lanes["heavy_cpus"]] + [job["cpus"] or 0 for job in jobs]))
        else:
            self._move(row, "wait_light", mem=lanes["light_mem_mib"], cpus=lanes["light_cpus"])

    def _heavy(self, jobs):
        lanes = self.cfg["lanes"]
        return any((job["mem"] or 0) > lanes["light_mem_mib"] or (job["cpus"] or 0) > lanes["light_cpus"] for job in jobs)

    def _move(self, row, lease, outcome=None, **values):
        now = self.clock()
        self._advance(row, now)
        if outcome:
            self.store.run("UPDATE waits SET end=?, outcome=? WHERE task=? AND end IS NULL", now, outcome, row["id"])
        if lease in policy.WAITING:
            self.store.run("INSERT INTO waits(task, lane, start) VALUES(?, ?, ?)", row["id"], lease[5:], now)
        if lease == "idle":
            values |= dict(base=0, mem=0)
        self.store.set("tasks", row["id"], lease=lease, since=now, applied=0, **values)

    def _advance(self, row, now):
        """Charge the time since the last change to the queue clock if the task could do nothing but wait."""
        step = max(0, now - row["clock"]) if self._queueing(row) else 0
        self.store.set("tasks", row["id"], clock=max(now, row["clock"]), queued=row["queued"] + step)

    @staticmethod
    def _queueing(row):
        return bool(row["lease"] in policy.WAITING and not row["model"])

    def _pressed(self):
        limit = self.cfg["memory"]["stop_psi_some_avg10"]
        return (self.memory["available"] < self.cfg["memory"]["stop_available_mib"]
                or limit is not None and self.memory["psi"] is not None and self.memory["psi"] >= limit)

    def _end(self, job, state, reason, **values):
        self.store.set("jobs", job["id"], state=state, reason=reason, ended=self.clock(), **values)

    def _jobs(self, task, *states):
        marks = ",".join("?" * len(states))
        return self.store.all(f"SELECT * FROM jobs WHERE task=? AND state IN ({marks}) ORDER BY id", task, *states)

    def _rows(self, *states):
        marks = ",".join("?" * len(states))
        return self.store.all(f"SELECT * FROM tasks WHERE state IN ({marks}) ORDER BY opened, id", *states)

    def _open(self, task):
        row = self.store.one("SELECT * FROM tasks WHERE id=?", task)
        if not row:
            raise Refused(404, "no such task")
        return row

    def _leases(self):
        """Every lease that holds RAM. A closing task keeps its share until its container is gone, but waits for nothing."""
        leases = []
        for row in self._rows("open", "closing"):
            leases.append(self._lease(row))
            if row["state"] == "closing" and row["lease"] in policy.WAITING:
                leases[-1].state = "idle"
        return leases

    @staticmethod
    def _lease(row):
        return policy.Lease(row["id"], row["lease"], row["usage"], row["base"], row["mem"], row["since"])

    def _notify(self):
        self.wake.set()

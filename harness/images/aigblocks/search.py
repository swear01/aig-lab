"""Parts of a search: snapshot pool, selection, acceptance, time budget and jobs."""

from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import time

from .core import load
from .measure import score


class Pool:
    """Snapshots on disk: index.jsonl plus one AIGER file per snapshot. Any id can be resumed."""

    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.index = self.directory / "index.jsonl"

    def entries(self):
        if not self.index.exists():
            return []
        return [json.loads(line) for line in self.index.read_text().splitlines() if line.endswith("}")]

    def add(self, graph, source="", parent=None, checked=False):
        """Store a graph and return its id. Safe with several threads or processes."""
        graph = load(graph)
        with open(self.directory / "lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            entries = self.entries()
            number = len(entries)
            graph.write(self.path(number))
            now = time.time()
            entry = dict(id=number, parent=parent, ands=graph.ands, depth=graph.depth, source=source,
                         checked=checked, time=round(now - (entries[0]["at"] if entries else now), 1), at=now)
            with self.index.open("a") as stream:
                stream.write(json.dumps(entry) + "\n")
        return number

    def path(self, number):
        return self.directory / f"{number:06d}.aig"

    def get(self, number):
        return load(self.path(number))

    def best(self, max_depth=None, checked=False):
        """Entry with the fewest ANDs within max_depth (else the closest to it), or None.

        checked=True ignores snapshots that were stored without an equivalence check.
        """
        def key(entry):
            return (0 if max_depth is None else max(0, entry["depth"] - max_depth), entry["ands"], entry["depth"])
        return min((e for e in self.entries() if e["checked"] or not checked), key=key, default=None)

    def pareto(self):
        """Entries no other entry beats in both ANDs and depth."""
        front = []
        for entry in sorted(self.entries(), key=lambda e: (e["depth"], e["ands"])):
            if not front or entry["ands"] < front[-1]["ands"]:
                front.append(entry)
        return front


def select(pool, how, rng, max_depth=None):
    """Pick the snapshot to continue from: how is "best", "random", "pareto" or "latest"."""
    entries = pool.entries()
    if not entries:
        raise ValueError("the pool is empty")
    if how == "best":
        return pool.best(max_depth)
    if how == "random":
        return rng.choice(entries)
    if how == "pareto":
        return rng.choice(pool.pareto())
    if how == "latest":
        return entries[-1]
    raise ValueError("how must be best, random, pareto or latest")


def weighted(steps, history, rng):
    """Pick a step in proportion to its success rate. history maps step -> (wins, runs)."""
    weights = [(history.get(s, (0, 0))[0] + 1) / (history.get(s, (0, 0))[1] + 2) for s in steps]
    return rng.choices(steps, weights)[0]


def accept(rule, candidate, current, limit=None):
    """Should a search move from current to candidate?

    rule is "strict" (better only), "equal" (not worse), "slack:K" (up to K more ANDs,
    default 1% of current and at least 2) or a function(candidate, current, limit) -> bool.
    """
    if callable(rule):
        return rule(candidate, current, limit)
    new, old = score(candidate, limit), score(current, limit)
    if rule == "strict":
        return new < old
    if rule == "equal":
        return new <= old
    kind, _, amount = rule.partition(":")
    if kind != "slack":
        raise ValueError("rule must be strict, equal, slack or slack:K")
    extra = int(amount) if amount else max(2, old[1] // 100)
    return new[0] < old[0] or new[0] == old[0] and new[1] <= old[1] + extra


class Budget:
    """Seconds to spend; None means no limit."""

    def __init__(self, seconds=None):
        self.end = None if seconds is None else time.monotonic() + seconds

    def left(self):
        return None if self.end is None else max(0.001, self.end - time.monotonic())

    def expired(self):
        return self.end is not None and time.monotonic() >= self.end

    def slice(self, fraction):
        """A new budget with this fraction of the time left."""
        return Budget(None if self.end is None else self.left() * fraction)


def _started(pid):
    """Start time of a live process, which tells a reused pid from the original."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    except OSError:
        return None
    return None if fields[0] == "Z" else fields[19]


class Job:
    """A background command recorded in a directory: log, pid and exit status."""

    def __init__(self, directory):
        self.directory = Path(directory)
        self.pid, self.stamp = json.loads((self.directory / "job.json").read_text())

    def _running(self):
        # A dead process has no start time, which must not match a job that never recorded one.
        stamp = _started(self.pid)
        return stamp is not None and stamp == self.stamp

    def status(self):
        """dict(state="running"|"done"|"stopped", code, log=last lines)."""
        code = None
        if (self.directory / "exit").exists():
            text = (self.directory / "exit").read_text().strip()
            code = int(text) if text else None
        running = code is None and self._running()
        log = (self.directory / "log").read_text(errors="replace").splitlines()
        return dict(state="running" if running else "done" if code is not None else "stopped",
                    code=code, log=log[-5:])

    def stop(self):
        """Stop the job and everything it started."""
        if self._running():
            try:
                os.killpg(self.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass  # it ended just now


def start(argv, directory):
    """Start a command in the background; it keeps running after this Python call ends."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    if (directory / "job.json").exists() and Job(directory).status()["state"] == "running":
        raise ValueError(f"a job is already running in {directory}")
    (directory / "exit").unlink(missing_ok=True)
    with (directory / "log").open("w") as log:
        process = subprocess.Popen(["sh", "-c", '"$@"; echo $? > "$0"', str((directory / "exit").resolve()), *argv],
                                   stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                   start_new_session=True)
    (directory / "job.json").write_text(json.dumps([process.pid, _started(process.pid)]))
    return Job(directory)


def parallel(function, items, jobs=None):
    """Run function(item) on several threads. Return [(item, result or the exception)]."""
    def guarded(item):
        try:
            return item, function(item)
        except Exception as error:
            return item, error

    with ThreadPoolExecutor(jobs or len(os.sched_getaffinity(0))) as executor:
        return list(executor.map(guarded, items))

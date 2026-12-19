"""Search for the smallest equivalent AIG within a depth limit.

Several workers apply randomly chosen ABC flows (and, with --aig, GPU aig
flows) to the best graph they hold. A result is kept only when its depth is
at most the limit, and a new best is accepted only after ABC cec proves it
equivalent to the input. The output file is rewritten at every improvement,
so stopping the search early still leaves the best graph found.

    python3 -m aigsearch in.aig out.aig --max-depth 24 --time 60
    python3 -m aigsearch in.aig out.aig --max-depth 24 --time 60 --seed 3 --jobs 4 --aig

Run it detached for long searches (see the background-search section of
README.txt) and read the log. It prints one JSON line when it ends. The exit
status is 1 when no graph within the depth limit was found (out.aig then holds
the shallowest graph seen) and 2 when the input or a tool cannot be used or no flow completed. The input must be a binary AIGER file (.aig).
"""

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

AREA_FLOWS = (
    "resyn2; compress2rs",
    "compress2rs; compress2rs",
    "resyn2rs; dc2",
    "dc2; dch -f; if -K 6 -a; mfs2 -W 20; strash; dc2",
    "dch -f; if -K 4 -a; mfs2; strash; compress2rs",
    "&get; &dch -f; &if -a -K 6; &mfs -e; &st; &put; compress2rs",
    "&get; &dch -f; &if -a -K 4; &mfs -e; &st; &put; compress2rs; balance",
    "refactor -z; rewrite -z; resub -K 8 -N 2; rewrite -z; balance",
    "&get; &deepsyn -T {t}; &put",
)
DEPTH_FLOWS = (
    "dch -f; if -g -K 6; strash; balance",
    "&get; &sopb; &dsdb; &st; &b -d; &put",
    "&get; &dch -f; &if -g -K 6; &st; &put",
    "dch -f; if -K 4 -a; strash; balance; compress2rs",
    "balance; rewrite -l; refactor -l; balance",
)
AIG_FLOWS = ("kick3 --max-depth {L}", "polish --max-depth {L}", "qualrs --max-depth {L}")


def abc(commands, timeout=None):
    result = subprocess.run(["abc", "-c", commands], capture_output=True, text=True, timeout=timeout)
    return result.stdout + result.stderr


def measure(path, seconds):
    """Return (ANDs, levels) as ABC reports them, or None when the file cannot be read in time."""
    try:
        found = re.search(r"and =\s*(\d+)\s+lev =\s*(\d+)", abc(f"read_aiger {path}; print_stats", seconds))
    except subprocess.TimeoutExpired:
        return None
    return (int(found[1]), int(found[2])) if found else None


def equivalent(first, second, seconds):
    try:
        return "are equivalent" in abc(f"cec {first} {second}", seconds)
    except subprocess.TimeoutExpired:
        return False


class Search:
    def __init__(self, source, out, limit, seconds, seed, jobs, use_aig, work):
        self.source, self.out, self.limit = source, out, limit
        self.deadline = time.monotonic() + seconds
        self.seed, self.jobs, self.use_aig, self.work = seed, jobs, use_aig, work
        self.lock = threading.Lock()
        self.best = measure(source, max(1.0, seconds))
        if self.best is None:
            raise ValueError(f"ABC cannot read {source} in time: it must be a binary AIGER file")
        self.start = self.best
        self.best_path = work / "best.aig"
        shutil.copy(source, self.best_path)
        self.wins = Counter()
        self.runs = 0
        self.aig_failed = False
        self.aig_runs = self.aig_failures = 0
        self.aig_error = ""
        self.errors = []
        self.failed = threading.Event()

    def score(self, size):
        ands, depth = size
        return (max(0, depth - self.limit), ands)

    def left(self):
        return self.deadline - time.monotonic()

    def flow(self, rng, current):
        """Return the ABC commands or aig script for one random step."""
        if self.score(current)[0]:
            return rng.choice(DEPTH_FLOWS)
        if self.use_aig and not self.aig_failed and rng.random() < 0.15:
            return "aig:" + rng.choice(AIG_FLOWS).format(L=self.limit)
        pool = DEPTH_FLOWS if rng.random() < 0.15 else AREA_FLOWS
        return rng.choice(pool).format(t=max(1, min(5, int(self.left()))))

    def apply(self, flow, source, target):
        """Run one flow from source into target. Return True when target was written."""
        budget = max(1.0, self.left())
        target.unlink(missing_ok=True)
        try:
            if flow.startswith("aig:"):
                script = target.with_suffix(".txt")
                script.write_text(f"read {source}\n{flow[4:]}\nwrite {target}\n")
                result = subprocess.run(["aig", "-f", str(script)], capture_output=True, timeout=budget)
                with self.lock:
                    self.aig_runs += 1
                    if not target.exists():
                        self.aig_failed = True
                        self.aig_failures += 1
                        lines = (result.stderr + result.stdout).decode(errors="replace").strip().splitlines()
                        self.aig_error = lines[-1] if lines else f"exit {result.returncode} with no output"
            else:
                abc(f"read_aiger {source}; {flow}; write_aiger {target}", budget)
        except subprocess.TimeoutExpired:
            return False
        return target.exists()

    def offer(self, path, size):
        """Make path the global best if it is better and ABC proves it equivalent to the input."""
        with self.lock:
            if self.score(size) >= self.score(self.best):
                return False
        if not equivalent(self.source, path, max(1.0, self.left())):
            return False
        with self.lock:
            if self.score(size) >= self.score(self.best):
                return False
            self.best = size
            shutil.copy(path, self.best_path)
            self.write_out(path)
        print(f"best ands={size[0]} depth={size[1]} t={time.monotonic() - self.t0:.0f}s", file=sys.stderr, flush=True)
        return True

    def write_out(self, path):
        temporary = self.out.with_name(self.out.name + ".tmp")
        shutil.copy(path, temporary)
        os.replace(temporary, self.out)

    def guarded(self, index):
        try:
            self.worker(index)
        except Exception as error:
            with self.lock:
                self.errors.append(error)
            self.failed.set()

    def worker(self, index):
        rng = random.Random(self.seed * 1000 + index)
        folder = self.work / f"w{index}"
        folder.mkdir()
        current_path, trial = folder / "cur.aig", folder / "trial.aig"
        with self.lock:
            shutil.copy(self.best_path, current_path)
            current = self.best
        while self.left() > 1 and not self.failed.is_set():
            flow = self.flow(rng, current)
            if not self.apply(flow, current_path, trial):
                continue
            size = measure(trial, max(1.0, self.left()))
            with self.lock:
                self.runs += 1
            if size is None:
                continue
            if size[1] > self.limit and not flow.startswith("aig:"):
                repaired = folder / "repair.aig"
                if self.apply(rng.choice(DEPTH_FLOWS), trial, repaired):
                    other = measure(repaired, max(1.0, self.left()))
                    if other is not None and self.score(other) < self.score(size):
                        shutil.copy(repaired, trial)
                        size = other
            if self.offer(trial, size):
                with self.lock:
                    self.wins[flow] += 1
            slack = max(2, current[0] // 100)
            if self.score(size)[0] < self.score(current)[0] or (
                    self.score(size)[0] == self.score(current)[0] and size[0] <= current[0] + slack):
                shutil.copy(trial, current_path)
                current = size
            if rng.random() < 0.1:
                with self.lock:
                    shutil.copy(self.best_path, current_path)
                    current = self.best

    def run(self):
        self.t0 = time.monotonic()
        self.out.parent.mkdir(parents=True, exist_ok=True)
        if self.score(self.start)[0] == 0:
            self.write_out(self.source)
        threads = [threading.Thread(target=self.guarded, args=(i,)) for i in range(self.jobs)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        if self.errors:
            raise self.errors[0]
        if not self.runs:
            raise RuntimeError("no flow completed")
        self.write_out(self.best_path)
        ok = self.best[1] <= self.limit
        summary = dict(start_ands=self.start[0], start_depth=self.start[1], ands=self.best[0],
                       depth=self.best[1], max_depth=self.limit, within_limit=ok, runs=self.runs,
                       seconds=round(time.monotonic() - self.t0, 1), improvements=dict(self.wins), aig_failed=self.aig_failed,
                       aig_runs=self.aig_runs, aig_failures=self.aig_failures, aig_error=self.aig_error)
        print(json.dumps(summary), flush=True)
        return 0 if ok else 1


def positive(kind):
    def parse(text):
        value = kind(text)
        if not 0 < value < float("inf"):
            raise argparse.ArgumentTypeError(f"must be positive: {text}")
        return value
    return parse


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("source", type=Path, help="binary AIGER input")
    parser.add_argument("out", type=Path, help="where to write the best graph")
    parser.add_argument("--max-depth", type=positive(int), required=True, help="depth limit L of the result")
    parser.add_argument("--time", type=positive(float), required=True, help="seconds of search")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--jobs", type=positive(int), help="parallel workers (default: usable cores)")
    parser.add_argument("--aig", action="store_true", help="also use the GPU aig flows")
    args = parser.parse_args(argv)
    jobs = args.jobs or len(os.sched_getaffinity(0))
    try:
        with tempfile.TemporaryDirectory(prefix="aigsearch-") as work:
            search = Search(args.source.resolve(), args.out.resolve(), args.max_depth, args.time,
                            args.seed, jobs, args.aig, Path(work))
            return search.run()
    except Exception as error:
        print(f"aigsearch: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

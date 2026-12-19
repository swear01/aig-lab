"""Example search built only from aigblocks: copy this script and make it your own.

Several workers each keep a graph, apply one step at a time (an ABC recipe,
&deepsyn or a GPU aig flow) and move to the result when the acceptance rule
says so. The best graph within the depth limit is written to the output as soon
as it passes the equivalence check, so stopping early still leaves a result.

    python3 -m aigsearch in.aig out.aig --max-depth 24 --time 60

Everything about the strategy can be changed from the command line:

    --step S           the steps to draw from, repeatable (recipe name, abc:CMDS,
                       gpu:CMDS, deepsyn:SECONDS); --aig adds the GPU flows
    --pick weighted    favour steps that have found improvements
    --accept RULE      strict, equal or slack:K
    --return-to HOW    best, random, pareto or latest snapshot, taken with
    --return-probability P
    --check WHEN       equivalence check on each new best, at the end, or never
    --pool DIR         keep snapshots; --keep accepted stores every move
    --resume ID        start the workers from snapshot ID of --pool
    --config FILE      JSON object with any of these options, e.g. {"time": 60,
                       "max-depth": 24, "step": ["compress", "dsd"], "aig": true}

For anything else, copy this file and /opt/python/aigblocks to your work
directory, edit them and run them there with the same command.

It prints one JSON line when it ends. The exit status is 1 when no graph within
the depth limit was found (out.aig then holds the best graph seen) and 2 when
the input or a tool cannot be used or no step completed.
"""

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import random
import sys
import tempfile
import threading
import time

from aigblocks import AREA, DEPTH, GPU_FLOWS, RECIPES, Budget, Pool, ToolError, accept, apply, check, load, parallel, score, select, weighted

DEFAULT_STEPS = (*AREA, *DEPTH, "deepsyn:5")
GPU_STEPS = tuple(f"gpu:{flow}" for flow in GPU_FLOWS[:3])


def check_step(step):
    """Reject a mistyped step before the search starts."""
    kind, colon, body = step.partition(":")
    known = body and (kind in ("abc", "gpu") or kind == "deepsyn" and body.isdigit()) if colon else step in RECIPES
    if not known:
        raise ValueError(f"unknown step {step!r}")


class Search:
    def __init__(self, source, out, max_depth, seconds, pool, *, seed=1, jobs=None, steps=None, aig=False,
                 pick="uniform", rule="slack", return_to="best", return_probability=0.1, checking="best",
                 keep="best", resume=None):
        self.source, self.out = load(source), Path(out)
        self.limit, self.seconds, self.pool = max_depth, seconds, pool
        self.seed, self.jobs = seed, jobs or len(os.sched_getaffinity(0))
        self.custom = bool(steps)
        for step in steps or ():
            check_step(step)
        self.steps = list(steps or DEFAULT_STEPS) + (list(GPU_STEPS) if aig else [])
        self.pick, self.rule, self.return_to = pick, rule, return_to
        self.return_probability, self.checking, self.keep = return_probability, checking, keep
        accept(rule, self.source, self.source, max_depth)  # reject a bad rule before searching
        self.lock = threading.Lock()
        self.first = self.source
        if resume is not None:
            self.first = pool.get(resume)
            if not check(self.first, self.source)["equivalent"]:
                raise ValueError(f"snapshot {resume} is not equivalent to the input")
        start_id = pool.add(self.source, "input", checked=True) if resume is None else resume
        self.first_id = start_id
        self.best, self.best_id = self.source, start_id if resume is None else None
        if score(self.first, max_depth) < score(self.source, max_depth):
            self.best, self.best_id = self.first, start_id
        self.improved = [self.best]
        self.history = {}
        self.wins = Counter()
        self.runs = 0
        self.gpu_failed = False
        self.gpu_runs = self.gpu_failures = 0
        self.gpu_error = self.error = ""

    # The strategy: change these four methods to search differently.

    def choose(self, rng, current):
        """The next step for a worker that holds current, or None when no step is left."""
        steps = [s for s in self.steps if not (self.gpu_failed and s.startswith("gpu:"))]
        if not steps:
            return None
        deep = [s for s in steps if s in DEPTH]
        if current.depth > self.limit and deep:
            steps = deep
        elif not self.custom:
            gpu = [s for s in steps if s.startswith("gpu:")]
            area = [s for s in steps if s not in deep and s not in gpu]
            draw = rng.random()
            steps = gpu if gpu and draw < 0.15 else deep if draw < 0.3 else area
        if self.pick == "weighted":
            return weighted(steps, self.history, rng)
        return rng.choice(steps)

    def repair(self, rng, candidate, budget):
        """One depth recipe on a result that is over the limit."""
        try:
            fixed = apply(candidate, rng.choice(DEPTH), timeout=budget.left())
        except ToolError:
            return candidate
        return fixed if score(fixed, self.limit) < score(candidate, self.limit) else candidate

    def moves(self, candidate, current):
        """Whether a worker continues from candidate."""
        return accept(self.rule, candidate, current, self.limit)

    def restart(self, rng, current, current_id):
        """Sometimes go back to an earlier snapshot."""
        if rng.random() >= self.return_probability:
            return current, current_id
        if self.return_to == "best":
            with self.lock:
                return self.best, self.best_id
        number = select(self.pool, self.return_to, rng, self.limit)["id"]
        graph = self.pool.get(number)
        # snapshots stored without a check are only used once proven equivalent
        return (graph, number) if check(graph, self.source)["equivalent"] else (current, current_id)

    # Bookkeeping.

    def offer(self, candidate, step, parent):
        """Make candidate the best if it is better (and equivalent). Return its snapshot id or None."""
        with self.lock:
            if score(candidate, self.limit) >= score(self.best, self.limit):
                return None
        if self.checking == "best" and not check(candidate, self.source)["equivalent"]:
            return None
        with self.lock:
            if score(candidate, self.limit) >= score(self.best, self.limit):
                return None
            self.best = candidate
            self.best_id = self.pool.add(candidate, step, parent, self.checking == "best")
            self.improved.append(candidate)
            self.wins[step] += 1
            if self.checking != "end":
                self.write_out(candidate)
            print(f"best ands={candidate.ands} depth={candidate.depth} id={self.best_id} "
                  f"t={time.monotonic() - self.t0:.0f}s", file=sys.stderr, flush=True)
            return self.best_id

    def write_out(self, graph):
        temporary = self.out.with_name(f"{self.out.stem}.tmp{self.out.suffix}")
        graph.write(temporary)
        os.replace(temporary, self.out)

    def step(self, name, graph, budget, rng):
        """Apply one step, or return None. A GPU step that fails turns the GPU steps off."""
        gpu = name.startswith("gpu:")
        try:
            result = apply(graph, name, self.limit, max(1.0, budget.left()), rng.randrange(101))
        except ToolError as error:
            if "timed out" not in str(error):
                with self.lock:
                    self.error = str(error)
                    if gpu:
                        self.gpu_runs += 1
                        self.gpu_failures += 1
                        self.gpu_failed = True
                        lines = str(error).strip().splitlines()
                        self.gpu_error = lines[-1]
            return None
        with self.lock:
            self.runs += 1
            self.gpu_runs += gpu
        return result

    def worker(self, index, budget):
        rng = random.Random(self.seed * 1000 + index)
        current, current_id = self.first, self.first_id
        while budget.left() > 1:
            name = self.choose(rng, current)
            if name is None:
                break
            candidate = self.step(name, current, budget, rng)
            if candidate is None:
                time.sleep(0.05)  # do not spin on a step that fails at once
                continue
            if candidate.depth > self.limit and not name.startswith("gpu:"):
                candidate = self.repair(rng, candidate, budget)
            new_id = self.offer(candidate, name, current_id)
            with self.lock:
                wins, runs = self.history.get(name, (0, 0))
                self.history[name] = (wins + (new_id is not None), runs + 1)
            if self.moves(candidate, current):
                if new_id is None and self.keep == "accepted":
                    new_id = self.pool.add(candidate, name, current_id)
                current, current_id = candidate, current_id if new_id is None else new_id
            current, current_id = self.restart(rng, current, current_id)

    def run(self):
        """Search and return the summary. The output file holds the best verified graph."""
        self.t0 = time.monotonic()
        budget = Budget(self.seconds)
        self.out.parent.mkdir(parents=True, exist_ok=True)
        if self.best.depth <= self.limit:
            self.write_out(self.best)
        for _, error in parallel(lambda i: self.worker(i, budget), range(self.jobs), self.jobs):
            if error is not None:
                raise error
        if not self.runs:
            raise RuntimeError(f"no step completed: {self.error or 'out of time'}")
        if self.checking == "end":
            self.best = next(g for g in reversed(self.improved)
                             if g is self.source or check(g, self.source)["equivalent"])
        self.write_out(self.best)
        return dict(start_ands=self.source.ands, start_depth=self.source.depth, ands=self.best.ands,
                    depth=self.best.depth, max_depth=self.limit, within_limit=self.best.depth <= self.limit,
                    runs=self.runs, seconds=round(time.monotonic() - self.t0, 1), improvements=dict(self.wins),
                    checked=self.checking, snapshots=len(self.pool.entries()), aig_failed=self.gpu_failed,
                    aig_runs=self.gpu_runs, aig_failures=self.gpu_failures, aig_error=self.gpu_error)


def positive(kind):
    def parse(text):
        value = kind(text)
        if not 0 < value < float("inf"):
            raise argparse.ArgumentTypeError(f"must be positive: {text}")
        return value
    return parse


def parser():
    p = argparse.ArgumentParser(prog="aigsearch", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("source", type=Path, help="AIGER input")
    p.add_argument("out", type=Path, help="where to write the best graph")
    p.add_argument("--max-depth", type=positive(int), help="depth limit L of the result (required)")
    p.add_argument("--time", type=positive(float), help="seconds of search (required)")
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--jobs", type=positive(int), help="parallel workers (default: usable cores)")
    p.add_argument("--aig", action="store_true", help="also use the GPU aig flows")
    p.add_argument("--step", action="append", help="replace the step list, repeatable")
    p.add_argument("--pick", choices=("uniform", "weighted"), default="uniform")
    p.add_argument("--accept", default="slack")
    p.add_argument("--return-to", choices=("best", "random", "pareto", "latest"), default="best")
    p.add_argument("--return-probability", type=float, default=0.1)
    p.add_argument("--check", choices=("best", "end", "never"), default="best")
    p.add_argument("--pool", type=Path, help="snapshot directory (default: temporary)")
    p.add_argument("--keep", choices=("best", "accepted"), default="best")
    p.add_argument("--resume", type=int, help="snapshot id of --pool to start from")
    p.add_argument("--config", type=Path, help="JSON object of options; the command line wins")
    return p


def with_config(argv):
    """Put the options of --config before the command line."""
    probe = argparse.ArgumentParser(add_help=False)
    probe.add_argument("--config", type=Path)
    probe.add_argument("--step", action="append")
    known = probe.parse_known_args(argv)[0]
    if not known.config:
        return argv
    options = []
    for key, value in json.loads(known.config.read_text()).items():
        flag = "--" + key.replace("_", "-")
        if flag == "--step":
            if not known.step:
                options += [f"--step={item}" for item in value]
        elif value is True:
            options.append(flag)
        elif value is not False:
            options.append(f"{flag}={value}")
    return options + argv


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    p = parser()
    try:
        argv = with_config(argv)
    except (OSError, ValueError, AttributeError, TypeError) as error:
        p.error(f"--config: {error}")
    args = p.parse_args(argv)
    if args.max_depth is None or args.time is None:
        p.error("--max-depth and --time are required")
    if args.resume is not None and not args.pool:
        p.error("--resume needs --pool")
    try:
        with tempfile.TemporaryDirectory(prefix="aigsearch-") as temporary:
            search = Search(args.source, args.out, args.max_depth, args.time, Pool(args.pool or temporary),
                            seed=args.seed, jobs=args.jobs, steps=args.step, aig=args.aig, pick=args.pick,
                            rule=args.accept, return_to=args.return_to,
                            return_probability=args.return_probability, checking=args.check, keep=args.keep,
                            resume=args.resume)
            summary = search.run()
    except Exception as error:
        print(f"aigsearch: {error}", file=sys.stderr)
        return 2
    print(json.dumps(summary), flush=True)
    return 0 if summary["within_limit"] else 1


if __name__ == "__main__":
    sys.exit(main())

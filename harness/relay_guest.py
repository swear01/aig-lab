"""Wall-clock ABC and exact resynthesis relay. No model or truth file in the guest."""

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from functools import cache
import hashlib
import json
import math
from pathlib import Path
import random
import subprocess
import sys
from threading import Lock
import time

from harness.baseline_guest import size
from harness.containers import cpu, read as read_cgroup
from harness import relay_joint
from harness.relay_abc import Session
from harness.relay_escape import Alternatives
from harness.relay_logic import Window, cpu_pairs


def keep(front, graph):
    _, area, depth = graph
    if any(a <= area and d <= depth for _, a, d in front):
        return False
    front[:] = [g for g in front if g[1] < area or g[2] < depth]
    front.append(graph)
    return True


def gain(front, graph):
    """Fall of the weighted log area (weight 1/d, as in front_score) if this graph joins the front.

    A depth without a circuit so far counts as a halved area, the cap of front_score.
    """
    _, area, depth = graph
    points = sorted((d, a) for _, a, d in front)
    total = 0
    for level in range(max(1, depth), max(depth, points[-1][0]) + 1):
        old = min((a for d, a in points if d <= level), default=None)
        if old is None:
            total += math.log(2) / level
        elif old <= area:
            break
        else:
            total += min(math.log(2), math.log(old / max(1, area))) / level
    return total


def spread(front, depth, spent):
    """Least time served first, including a separate bucket for each shallow point."""
    eligible = [g for g in front if g[2] <= depth]
    if not eligible:
        return min(front, key=lambda g: g[2])
    return min(eligible, key=lambda g: (spent[g[2]], g[2]))


class Flows:
    """Choose the ABC flow for a graph; callers hold the lock.

    `skip_repeats` avoids a flow without {seed} on a graph it already ran on, since the result would be the same.
    `equal_time` takes the flow that used the least time so far instead of a random one, so that slow
    flows do not take most of it. A running flow comes last, because its time is not known yet.
    `max_timeouts` drops a flow for good once its count of timeouts gets there, where each finished run
    takes one off the count; 0 never drops any.
    """

    def __init__(self, recipes, skip_repeats, equal_time, max_timeouts):
        self.recipes, self.skip_repeats, self.equal_time = recipes, skip_repeats, equal_time
        self.max_timeouts = max_timeouts
        self.done, self.seconds, self.running, self.late = set(), Counter(), Counter(), Counter()

    def pick(self, graph, rng, stats):
        key = hashlib.sha256(graph).digest() if self.skip_repeats else None
        left = [r for r in self.recipes if (key, r) not in self.done
                and not 0 < self.max_timeouts <= self.late[r]]
        stats["skipped_flows"] += len(self.recipes) - len(left)
        left = left or self.recipes
        if self.equal_time:
            recipe = min(left, key=lambda r: (self.running[r], self.seconds[r], rng.random()))
        else:
            recipe = rng.choice(left)
        if self.skip_repeats and "{seed}" not in recipe:
            self.done.add((key, recipe))
        self.running[recipe] += 1
        return recipe

    def finish(self, recipe, seconds, timed_out):
        """Record a run. `timed_out` is None if the search ended first, which says nothing about the flow."""
        self.running[recipe] -= 1
        if timed_out is not None:
            self.late[recipe] = max(0, self.late[recipe] + (1 if timed_out else -1))
        self.seconds[recipe] += seconds


# One search calls run() once per relay stage of its schedule. Later stages keep what the flows showed before.
shared_flows = cache(Flows)


def run(cfg, mode, seed, starts, depth, pairs=cpu_pairs):
    front = []
    templates = [(path.read_bytes(), *size(path)) for path in starts]
    for graph in templates:
        keep(front, graph)
    flows = cfg["short_flows"]
    long = cfg["extra_flows"]
    chooser = None
    if "flow_choice" in cfg:
        chooser = shared_flows(tuple(flows), **cfg["flow_choice"])
        chooser.running.clear()
    lock = Lock()
    spent = {False: Counter(), True: Counter()}
    # Per ABC flow or kind of resynthesis step: how often it ran, how long, and what it added.
    # "joint" steps try pairs of gates first and then single ones, so both share one entry.
    sources = defaultdict(Counter)
    native = None
    if "native_flags" in cfg:
        from harness.relay_native import Native
        native = Native("/relay_native.so")
    start = time.monotonic()
    end = start + cfg["wall_seconds"]

    def remaining_time():
        remaining = end - time.monotonic()
        if "cpu_seconds" in cfg:
            remaining = min(remaining, (cfg["cpu_seconds"] - cpu()) / cfg["jobs"])
        return remaining

    def worker(index):
        session = Session(cfg["abc_session_flows"]) if "abc_session_flows" in cfg else None
        try:
            return work(index, session)
        finally:
            if session:
                session.close()

    def work(index, session):
        rng = random.Random(f"{seed}:{index}")
        stats = Counter()
        exact = index >= cfg["abc_workers"] and mode not in ("short", "mixed")
        archive = Alternatives(cfg["alternatives"], native) if exact and "alternatives" in cfg else None
        current = None
        balanced = mode in ("spread", "joint")
        cached = None
        bucket = None
        steps = 0
        src, dst = Path(f"/work/{index}.aig"), Path(f"/work/{index}-out.aig")
        while remaining_time() > 0:
            if current is None or steps >= cfg["walk_steps"] or rng.random() < cfg["restart"]:
                with lock:
                    if rng.random() < cfg["template_probability"]:
                        current = rng.choice(templates)
                        stats["template"] += 1
                    elif balanced:
                        current = spread(front, depth, spent[exact])
                    elif rng.random() < cfg["headline_probability"]:
                        current = min(front, key=lambda g: (max(0, g[2] - depth), g[1]))
                    else:
                        current = rng.choice(front)
                if archive:
                    current, anchor, bucket = archive.restart(current, rng, stats)
                else:
                    anchor, bucket = current[1:]
                steps = 0
            steps += 1
            began = time.monotonic()
            if exact:
                if archive:
                    archive.misses += 1
                deadline = time.monotonic() + remaining_time()
                walk = "walk" in cfg
                joint = not walk and mode == "joint" and rng.random() < cfg["joint_probability"]
                if walk:
                    move = native.walk(current[0], current[2], cfg["walk"], rng, deadline, stats)
                elif native:
                    move = native.step(current[0], cfg, rng, deadline, stats, joint,
                                       explore=not archive or archive.ready)
                else:
                    window = Window(current[0])
                    move = relay_joint.search(window, cfg, rng, deadline, stats) if joint else None
                    if move is None:
                        move = window.search(cfg, rng, "walk" if balanced else mode, deadline, stats, pairs)
                seconds = time.monotonic() - began
                kind = "walk" if walk else "joint" if joint else "single"
                with lock:
                    spent[exact][bucket] += seconds
                    sources[kind].update(runs=1, seconds=seconds)
                if not move:
                    current = None
                    continue
                trial, op = move
            else:
                slow = rng.random() < cfg["long_probability"] and mode != "short"
                choose = chooser and not slow
                if choose:
                    with lock:
                        recipe = chooser.pick(current[0], rng, stats)
                else:
                    recipe = rng.choice(long if slow else flows)
                flow = recipe.replace("{seed}", str(rng.getrandbits(cfg["seed_bits"])))
                # A successful strash leaves that exact network in the ABC frame.
                reuse = session and session.remaining and cached is current[0] and session.process
                cached = None
                if reuse:
                    stats["reuse"] += 1
                else:
                    src.write_bytes(current[0])
                dst.unlink(missing_ok=True)
                remaining = remaining_time()
                if remaining <= 0:
                    break
                timed_out = False
                try:
                    load = "" if reuse else f"read_aiger {src}; "
                    command = f"{load}{flow}; strash; write_aiger {dst}"
                    timeout = min(cfg["flow_seconds"], remaining)
                    if session:
                        session.run(command, timeout)
                    else:
                        subprocess.run(["abc", "-c", command], stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, check=True, timeout=timeout)
                    trial = dst.read_bytes(), *size(dst)
                    cached = trial[0]
                except subprocess.TimeoutExpired:
                    timed_out = True if timeout == cfg["flow_seconds"] else None
                    stats["timeout"] += 1
                    with lock:
                        sources[recipe]["timeouts"] += 1
                    continue
                except (subprocess.CalledProcessError, FileNotFoundError):
                    stats["unfinished"] += 1
                    continue
                finally:
                    seconds = time.monotonic() - began
                    with lock:
                        spent[exact][bucket] += seconds
                        sources[recipe].update(runs=1, seconds=seconds)
                        if choose:
                            chooser.finish(recipe, seconds, timed_out)
                op = "long" if slow else "short"
            with lock:
                if remaining_time() <= 0:
                    break
                stats[op] += 1
                if op in ("neutral", "grow") and trial[1] > anchor + cfg["growth"]:
                    current = None
                    continue
                if op.startswith("wide_") and (trial[1] > anchor + cfg["growth"]
                                              or trial[2] > bucket + (archive.slack if archive else 0)):
                    current = None
                    continue
                if archive and trial[2] > bucket:
                    stats["deeper"] += 1
                source = sources[kind if exact else recipe]
                added = gain(front, trial)
                if keep(front, trial):
                    source.update(front=1, gain=added)
                    if archive:
                        archive.misses = 0
                    stats[op + "_front"] += 1
                    current = trial
                    anchor = trial[1]
                    bucket = trial[2]
                elif archive and trial[1] <= anchor + cfg["growth"] and trial[2] <= bucket + archive.slack:
                    archive.remember(trial, anchor, bucket, stats)
                    current = trial
                elif not archive and trial[1] <= anchor + cfg["growth"] and trial[2] <= max(current[2], depth):
                    # Charge off-front steps to the point that funded this walk.
                    current = trial
                else:
                    current = None
        return stats

    with ThreadPoolExecutor(cfg["jobs"]) as pool:
        counts = list(pool.map(worker, range(cfg["jobs"])))
    report = dict(counts=counts, cpu=cpu(), wall=time.monotonic() - start,
                  abc_depth_seconds=spent[False], exact_depth_seconds=spent[True],
                  sources=sources)
    report["cgroup"] = read_cgroup()
    return front, report


if __name__ == "__main__":
    cfg = json.loads(Path(sys.argv[1]).read_bytes())
    mode, seed = sys.argv[2:4]
    source = Path("/starts")
    starts = sorted(source.glob("*.aig"))
    front, report = run(cfg, mode, int(seed), starts, int(sys.argv[4]))
    report["front"] = []
    for i, (graph, area, depth) in enumerate(front):
        name = f"{i}.aig"
        Path("/out", name).write_bytes(graph)
        report["front"].append(dict(file=name, ands=area, depth=depth))
    print(json.dumps(report))

"""Transfer unopened V4 work to one seed-ordered dispatcher, preserving all live clients and tunnels."""
import argparse
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from collections import Counter
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import threading
import time

from agentq import agents
from agentq.freehand import kit, run
from harness.baseline import git
from harness.common import dump, read
from harness.v4.dispatch import check_account
from harness.v4.fleet import Fleet


def proc(pid):
    # The named dispatch and its children use python and ssh, no spaces in comm.
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    return fields[0], int(fields[1]), int(fields[19])


def freeze(pid, birth, command):
    """PID reuse safe. Never signal the group, descendants, or an unrecognized process."""
    fd = os.pidfd_open(pid)
    try:
        args = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")[:-1]
        state, _, start = proc(pid)
        if start != birth or args != list(map(os.fsencode, command)) or state not in ("S", "R"):
            raise RuntimeError("wrong old controller")
        signal.pidfd_send_signal(fd, signal.SIGSTOP)
    finally:
        os.close(fd)


def append(path, **data):
    with path.open("a") as log:
        print(json.dumps(dict(time=time.time(), **data)), file=log, flush=True)


def rows(folder):
    path = folder / "runs.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines(True) if line.endswith("\n")]


def route(root, hosts, keys):
    """Rebuild the unique completion index without reading any scores or front data."""
    result = {}
    for h in hosts:
        for prefix in (h["prefix"], h["pool"]):
            for path in (root / prefix).glob("*/freehand-*/run.json"):
                key = path.parent.parent.name, int(path.parent.name.split("-")[1])
                if key not in keys or key in result:
                    raise RuntimeError("unexpected or duplicate completion")
                result[key] = prefix
    return result


def first_free(keys, reserved):
    return next((key for key in keys if key not in reserved), None)


def available_memory():
    fields = Path("/proc/meminfo").read_text().splitlines()
    return next(int(s.split()[1]) // 1024 for s in fields if s.startswith("MemAvailable:"))


class Lane:
    def __init__(self, root, h, config, jobs, pin, ceiling):
        self.root, self.host, self.jobs = root, h, jobs
        self.old, self.out = root / h["prefix"], root / h["pool"]
        self.path = root / h["host"]
        previous = read(self.old / "batch.json")
        old_cfg = previous["config"]
        cfg = run.load(self.path / "config.json")
        if cfg != old_cfg or previous["broker"] != read(self.path / "broker.json") or previous["dirty"]:
            raise ValueError("configuration drift")
        if {k: kit.digests(kit.case(Path(v))[1]) for k, v in cfg["cases"].items()} != previous["cases"]:
            raise ValueError("input drift")
        self.limit = len(h["cases"])
        self.target = self.limit
        self.cfg, self.broker = cfg, previous["broker"]
        self.scale = cfg["scale"]
        self.scale.update(start=self.limit, max=ceiling, grow=min(config["ramp_fraction"], self.scale["grow"]))
        cfg["rules"]["stages"] = config["decision"]
        facts = previous["execution_host"].copy()
        facts.pop("assignment", None)
        self.record = previous | dict(config=cfg, commit=pin, execution_host=facts, starts=[],
                                      original_commit=previous["commit"], scheduling=config)
        self.record["client_version"] = subprocess.check_output(["codex", "--version"], text=True).strip()
        self.active = {}
        self.stress = []
        self.config = config
        self.bad = False
        self.old_reviewed = 0
        self.seen = []
        self.next_scale = time.monotonic() + self.scale["every_seconds"]
        self.reset()
        self.fleet.client.call("GET", "/status")
        self.last_start = float("-inf")

    def reset(self):
        self.fleet = Fleet(self.cfg, self.path / "q", self.out, self.host["pool"], self.jobs,
                           Path.home(), self.broker["service"]["output_bytes"])

    def old_active(self):
        return max(0, self.limit - len(rows(self.old)))

    def sample(self, now):
        state = self.fleet.client.call("GET", f"/status?window={self.scale['every_seconds']}")
        # Reserve clients even while preparing and between broker jobs.
        count = max(state["tasks"], self.old_active() + len(self.active))
        state["agents"] = count
        mem = self.broker["memory"]
        host = state["host"]
        room = (state["admitting"] and state["free_mib"] >= mem["task_reserve_mib"]
                and host["available"] > mem["stop_available_mib"]
                and (host["psi"] is None or host["psi"] < self.config["psi_some_avg10"])
                and available_memory() >= self.config["controller_min_available_mib"])
        self.seen.append(state | dict(admitting=room))
        if now >= self.next_scale:
            previous = self.seen[0]["cpu"]
            cpu = state["cpu"]
            first = len(self.seen) > 1
            usage = (cpu["busy"] - previous["busy"]) / max(1, cpu["total"] - previous["total"])
            # Both the old and new runners count. Check live task pressure before growing.
            pressure = self.stress = self.pressure()
            load = dict(agents=max(x["agents"] for x in self.seen), queue=state["queue"]["p95"],
                        oldest=max(x["queue"]["oldest"] for x in self.seen), cpu=usage,
                        room=first and all(x["admitting"] for x in self.seen) and not pressure,
                        throttled=self.fleet.limited(), settled=False)
            self.target = agents.resize(self.target, self.scale, load)
            append(self.out / "scale.jsonl", target=self.target, load=load, pressure=pressure)
            self.seen = [self.seen[-1]]
            self.next_scale = now + self.scale["every_seconds"]
        append(self.out / "status.jsonl", **state, target=self.target, room=room)
        return (room and now - self.last_start >= self.cfg["stagger_seconds"] and not self.stress
                and count < min(self.target, self.scale["max"])
                and state["queue"]["oldest"] <= self.scale["queue_high_seconds"]
                and not self.fleet.stop.is_set() and not self.fleet.limited())

    def pressure(self):
        reasons = []
        safe_wait = self.cfg["task_seconds"] - self.cfg["budget"]["solve_seconds"] - self.cfg["budget"]["grace_seconds"]
        for directory in (self.old, self.out):
            ended = {row["task"] for row in rows(directory)}
            for path in directory.glob(f"{directory.name}-*.jsonl"):
                if path.stem in ended:
                    continue
                try:
                    task = self.fleet.client.call("GET", "/tasks/" + path.stem)
                except run.Rejected:
                    reasons.append("task unavailable")
                    continue
                if task["oom_kills"]:
                    reasons.append("OOM")
                if task["queue_seconds"] >= safe_wait:
                    reasons.append("wall guard")
        return reasons

    def start(self, key, executor):
        self.last_start = time.monotonic()
        index = self.jobs.index(next(job for job in self.jobs if job[1:] == key))
        self.record["starts"].append(dict(time=time.time(), seeds=[key[1]], cases=[key[0]]))
        dump(self.out / "batch.json", self.record)
        self.active[executor.submit(self.fleet.worker, index)] = key


def schedule(root, lanes, keys, plan, config, *, completed=None):
    marker = root / "quota.stop"
    reserved = set(completed) if completed is not None else {k for k in keys if k[1] == plan["seeds"][0]}
    with ThreadPoolExecutor(max_workers=sum(config["ceilings"])) as executor:
        while True:
            now = time.monotonic()
            done = route(root, [l.host for l in lanes], keys)
            counts = Counter(seed for case, seed in done)
            dump(root / "progress.json", dict(time=time.time(), counts=counts, completed=len(done)))
            for seed in plan["seeds"]:
                if counts[seed] != len(keys) // len(plan["seeds"]):
                    break
                if not (root / f"complete-{seed}").exists():
                    (root / f"complete-{seed}").touch()
            for lane in lanes:
                for future in list(lane.active):
                    if future.done():
                        future.result()
                        key = lane.active.pop(future)
                        if key not in done and not marker.exists():
                            # The atomic run.json rename may have raced the snapshot.
                            if not (lane.out / key[0] / f"freehand-{key[1]}" / "run.json").exists():
                                lane.bad = True
                if not marker.exists() and any(r["outcome"] != "complete" for r in rows(lane.old)[lane.old_reviewed:]):
                    lane.bad = True
                if lane.bad:
                    (root / "pool.error").touch()
            active = sum(l.old_active() + len(l.active) for l in lanes)
            if not active and len(done) == len(keys):
                return
            if active == 0 and all(l.bad for l in lanes):
                raise RuntimeError("all hosts halted")
            if marker.exists():
                for lane in lanes:
                    lane.fleet.halt("subscription limit reached", kill=True)
                if not active:
                    if any(l.bad or any(r["outcome"] == "invalid" or r.get("lost")
                                       for d in (l.old, l.out) for r in rows(d)) for l in lanes):
                        raise RuntimeError("manual infrastructure audit required")
                    while True:
                        threading.Event().wait(plan["quota_retry_seconds"])
                        if check_account(root, plan):
                            break
                    marker.unlink()
                    reserved = set(done)
                    for lane in lanes:
                        lane.old_reviewed = len(rows(lane.old))
                        lane.reset()
                    continue
            else:
                for lane in lanes:
                    if lane.bad:
                        continue
                    try:
                        admit = lane.sample(now)
                    except (OSError, run.Rejected) as exc:
                        lane.bad = True
                        append(root / "pool.error", host=lane.host["host"], error=type(exc).__name__)
                        continue
                    if admit and not marker.exists():
                        if key := first_free(keys, reserved):
                            reserved.add(key)
                            lane.start(key, executor)
                if not active and (all(l.bad for l in lanes) or len(reserved) == len(keys) and len(done) < len(keys)
                                   and not any(l.active for l in lanes)):
                    if len(route(root, [l.host for l in lanes], keys)) < len(keys):
                        raise RuntimeError("incomplete batch; inspect failed attempts")
            pending = [f for lane in lanes for f in lane.active]
            if pending:
                wait(pending, timeout=config["admission_seconds"], return_when=FIRST_COMPLETED)
            else:
                threading.Event().wait(config["admission_seconds"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--take-over", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    root = args.root.resolve()
    transfer = read(root / "transfer.json")
    plan, config = read(Path("configs/agentq/v4.json")), read(Path("configs/agentq/v4-pool.json"))
    pin = git("rev-parse", "HEAD")
    if git("status", "--porcelain") or pin != transfer["pin"]:
        raise RuntimeError("unverified successor")
    hosts = read(root / "hosts.json")
    jobs = [(f"t{i:02d}", case, seed) for seed in plan["seeds"]
            for i, case in enumerate(run.load(Path(plan["base"]))["cases"], 1)]
    lock = (root / "handoff.lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    lanes = [Lane(root, host | dict(pool="p" + str(i)), config, jobs, pin, ceiling)
             for i, (host, ceiling) in enumerate(zip(hosts, config["ceilings"], strict=True))]
    if any(l.out.exists() or set(l.host["cases"]) !=
           {p.parent.name for p in l.old.glob(f"*/freehand-{plan['seeds'][0]}")} for l in lanes):
        raise RuntimeError("unexpected original assignment")
    if not check_account(root, plan):
        raise RuntimeError("subscription not confirmed")
    print("Validated", [l.limit for l in lanes], "->", config["ceilings"], flush=True)
    if not args.take_over:
        return
    command = ["python3", "-Bu", "-m", "harness.v4.dispatch", str(root), "--launch"]
    freeze(transfer["pid"], transfer["birth"], command)
    if proc(transfer["pid"])[0] != "T":
        raise RuntimeError("parent stop not confirmed")
    if any(len(read(l.old / "batch.json")["starts"]) != 1 for l in lanes) or (root / f"complete-{plan['seeds'][0]}").exists():
        raise RuntimeError("legacy dispatch advanced; manual handoff required")
    dump(root / "handoff.json", transfer | dict(time=time.time(), policy=config))
    for lane in lanes:
        lane.out.mkdir()
        dump(lane.out / "batch.json", lane.record)
    dump(root / "pool-hosts.json", [l.host for l in lanes])
    schedule(root, lanes, [(case, seed) for _, case, seed in jobs], plan, config)


if __name__ == "__main__":
    main()

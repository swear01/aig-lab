"""Offline controller probe, incident log and one-shot recovery after a drained V4 pool."""
import argparse
from collections import Counter
import ctypes
import fcntl
import json
import os
from pathlib import Path
import select
import threading
import time

from harness.v4 import pool


def probe(threads):
    """Count the main thread. No clients, brokers or network."""
    ready = threading.Barrier(threads, timeout=60)
    release = threading.Event()

    def hold():
        memory = bytearray(1024 * 1024)
        ready.wait()
        release.wait()
        memory.clear()

    workers = []
    try:
        for _ in range(threads - 1):
            t = threading.Thread(target=hold)
            t.start()
            workers.append(t)
        ready.wait()
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith(("VmSize:", "Threads:", "VmRSS:")):
                print(line)
    finally:
        if len(workers) != threads - 1:
            ready.abort()
        release.set()
        for t in workers:
            t.join()


def observe(root, pid):
    """Wake on lane writes, record failures locally and end when the original pool exits."""
    paths = [root / h["pool"] for h in pool.read(root / "pool-hosts.json")]
    libc = ctypes.CDLL(None, use_errno=True)
    process = os.pidfd_open(pid)
    fd = -1
    try:
        fd = libc.inotify_init1(os.O_CLOEXEC)
        # IN_CLOSE_WRITE: ledger appends close the file after each row.
        for path in paths:
            if libc.inotify_add_watch(fd, os.fsencode(path), 0x008) < 0:
                raise OSError(ctypes.get_errno(), "cannot monitor lane")
        seen = set()
        exited = False
        while True:
            for path in paths:
                for row in pool.rows(path):
                    if row["outcome"] != "complete" and row["task"] not in seen:
                        seen.add(row["task"])
                        print(time.time(), row["task"], row["outcome"],
                              "MemoryError" if "MemoryError" in str(row.get("error")) else "other", flush=True)
            if exited:
                return
            events = select.select([fd, process], [], [])[0]
            exited = process in events
            if fd in events:
                os.read(fd, 65536)
    finally:
        os.close(process)
        if fd >= 0:
            os.close(fd)


def validate(root, lanes, keys, reviewed):
    """Every reservation must be settled; require explicit private review of all noncompletions."""
    done = pool.route(root, [lane.host for lane in lanes], keys)
    failures = []
    settled = Counter()
    for lane in lanes:
        if lane.old_active() or lane.fleet.client.call("GET", "/status")["tasks"]:
            raise RuntimeError("live tasks")
        for folder in (lane.old, lane.out):
            rows = pool.rows(folder)
            if (folder / "runs.jsonl").read_bytes()[-1:] != b"\n":
                raise RuntimeError("partial ledger")
            if folder == lane.out:
                if len(rows) != len(lane.record["starts"]):
                    raise RuntimeError("unsettled reservation")
                if Counter(s["cases"][0] for s in lane.record["starts"]) != Counter(r["name"] for r in rows):
                    raise RuntimeError("reservation mismatch")
            for row in rows:
                if row.get("lost") or row["outcome"] not in ("complete", "infrastructure", "not opened"):
                    raise RuntimeError("unresolved attempt")
                if row["outcome"] == "complete":
                    key = row["name"], row["seed"]
                    if done.get(key) != folder.name or row.get("audit"):
                        raise RuntimeError("completion mismatch")
                    settled[key] += 1
                else:
                    failures.append(row["task"])
    if Counter(done.keys()) != settled:
        raise RuntimeError("ledger/disk mismatch")
    if sorted(failures) != sorted(reviewed):
        raise RuntimeError("review does not match ledger")
    for lane in lanes:
        lane.old_reviewed = len(pool.rows(lane.old))
        prior = {r["task"] for r in pool.rows(lane.out)}
        for index, (_, name, seed) in enumerate(lane.jobs):
            if (name, seed) not in done:
                task, spec = lane.fleet.pick(index)
                if task in prior or spec["attempt"].exists() or (lane.out / f"{task}.jsonl").exists():
                    raise RuntimeError("attempt collision")
    return done


def recover(root, review, arena, launch):
    with (root / "handoff.lock").open("a") as lock:
        locked_recovery(root, review, arena, launch, lock)


def locked_recovery(root, review, arena, launch, lock):
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    if Path(f"/proc/{review['pid']}").exists() or (root / "quota.stop").exists():
        raise RuntimeError("pool still present or subscription paused")
    transfer = pool.read(root / "transfer.json")
    state, _, birth = pool.proc(transfer["pid"])
    if state != "T" or birth != transfer["birth"]:
        raise RuntimeError("original launcher not held")
    pin = pool.git("rev-parse", "HEAD")
    if pin != review["pin"] or pool.git("status", "--porcelain"):
        raise RuntimeError("unverified recovery checkout")
    plan = pool.read(Path("configs/agentq/v4.json"))
    cfg = pool.read(Path("configs/agentq/v4-pool.json"))
    hosts = pool.read(root / "pool-hosts.json")
    jobs = [(f"t{i:02d}", case, seed) for seed in plan["seeds"]
            for i, case in enumerate(pool.run.load(Path(plan["base"]))["cases"], 1)]
    keys = [(name, seed) for _, name, seed in jobs]
    lanes = [pool.Lane(root, h, cfg, jobs, transfer["pin"], ceiling)
             for h, ceiling in zip(hosts, cfg["ceilings"], strict=True)]
    for lane in lanes:
        saved = pool.read(lane.out / "batch.json")
        if saved != lane.record | {"starts": saved["starts"]}:
            raise RuntimeError("batch drift")
        lane.record = saved
    done = validate(root, lanes, keys, review["tasks"])
    print("complete", len(done), "remaining", len(keys) - len(done), flush=True)
    if not launch:
        return
    if not pool.check_account(root, plan):
        raise RuntimeError("subscription not confirmed")
    record = dict(review=review, time=time.time(), completed=len(done), arenas=arena)
    with (root / "recovery.json").open("x") as stream:
        json.dump(record, stream)
    for lane in lanes:
        lane.record["recovery"] = record
        pool.dump(lane.out / "batch.json", lane.record)
    if (root / "pool.error").exists():
        (root / "pool.error").rename(root / "pre-recovery.error")
    pool.schedule(root, lanes, keys, plan, cfg, completed=done)


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--probe", type=int)
    modes.add_argument("--observe", type=int)
    modes.add_argument("--review", type=Path)
    parser.add_argument("--launch", action="store_true")
    args = parser.parse_args()
    # glibc consumed this at startup. Never export it to any child.
    arenas = os.environ.pop("MALLOC_ARENA_MAX", None)
    if any(v is not None and v < 1 for v in (args.observe, args.probe)):
        parser.error("PID and thread count must be positive")
    if args.observe is not None:
        observe(args.root, args.observe)
    elif not arenas or not arenas.isdecimal() or not int(arenas):
        parser.error("set MALLOC_ARENA_MAX on the dispatcher only")
    elif args.probe is not None:
        probe(args.probe)
    else:
        recover(args.root.resolve(), pool.read(args.review), arenas, args.launch)

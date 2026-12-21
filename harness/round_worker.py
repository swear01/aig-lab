"""Dispatch independent host slots while the main process owns all coordinator RPCs."""

from collections import deque
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from contextlib import ExitStack
import math
import time

from harness import cpu_host, round_attempt
from harness.common import dump


def work(root, batch, truth_dir, rpc, heartbeat_seconds):
    """Return a drain reason. Lost leases and infrastructure failures halt this host."""
    if type(heartbeat_seconds) not in (int, float) or not math.isfinite(heartbeat_seconds) or heartbeat_seconds <= 0:
        raise ValueError("invalid round heartbeat")
    free = deque(batch["cpusets"])
    active = {}
    guard = batch.get("host_guard", {})
    done = failures = 0
    drain = None
    due = time.monotonic() + heartbeat_seconds

    def mark(folder, sent):
        if "round_policy" in batch:
            cfg = batch["round_policy"]
            deadline = sent + cfg["lease_seconds"] - cfg["worker_grace_seconds"]
            dump(folder / "progress.json", dict(halted=False, lease_deadline=deadline))

    def record(halted=False):
        running = [dict(round=job["round"], alias=job["alias"], case=job["case"], cpuset=job["cpuset"],
                        attempt=folder.name) for job, folder in active.values()]
        dump(root / "progress.json", dict(active=running, done=done, failures=failures, halted=halted, drain=drain))

    def renew():
        nonlocal due
        now = time.monotonic()
        if now >= due:
            # Neither frequent completions nor a slow RPC should postpone the next renewal.
            due = now + heartbeat_seconds
            for job, folder in active.values():
                sent = time.monotonic()
                rpc("renew", token=job["token"])
                mark(folder, sent)

    # Only a failed stage or a finished future may return a lease. An ambiguous RPC
    # failure or an interrupted sibling must leave its token to expire.
    failed = None
    with ProcessPoolExecutor(max_workers=len(free)) as pool:
        try:
            while True:
                while free and not drain:
                    if guard and cpu_host.quiet(batch):
                        drain = "backup_pause"
                        break
                    if "overcommit" in guard and not cpu_host.admit(guard):
                        if not active:
                            drain = "memory_pause"
                        break
                    renew()
                    slot = free.popleft()
                    sent = time.monotonic()
                    job = rpc("claim", cpuset=slot)["job"]
                    if job is None:
                        drain = "drained"
                        break
                    failed = job["token"]
                    if job["cpuset"] != slot:
                        raise ValueError("round assignment changed CPU slot")
                    folder = round_attempt.stage(root, batch, job)
                    mark(folder, sent)
                    future = pool.submit(round_attempt.execute, folder, job, truth_dir)
                    failed = None
                    active[future] = (job, folder)
                record()
                if not active:
                    return drain

                renew()
                timeout = max(0, due - time.monotonic())
                finished = wait(active, timeout=timeout, return_when=FIRST_COMPLETED).done
                for future in finished:
                    renew()
                    job, folder = active.pop(future)
                    free.append(job["cpuset"])
                    failed = job["token"]
                    row = future.result()
                    if row["state"] == "verified":
                        failed = None
                        rpc("complete", token=job["token"], row=row, attempt=folder.name)
                        done += 1
                    elif row["state"] == "infrastructure_error" and row.get("pressure_retry") is True:
                        failed = None
                        failures += 1
                        reply = rpc("fail", token=job["token"], reason="host_memory_pressure")
                        if reply.get("retry") is not True:
                            raise RuntimeError("host memory pressure retry limit reached")
                    else:
                        raise RuntimeError("round attempt failed infrastructure checks")
        except BaseException:
            # ProcessPoolExecutor.__exit__ waits for workers. Signal them before leaving.
            # A missing or damaged attempt must not prevent signalling the other slots.
            with ExitStack() as cleanup:
                if failed is not None:
                    failures += 1
                    cleanup.callback(rpc, "fail", token=failed, reason="infrastructure_error")
                cleanup.callback(record, halted=True)
                for _, folder in active.values():
                    cleanup.callback(dump, folder / "progress.json", dict(halted=True))
            raise

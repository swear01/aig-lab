"""Monitor dispatch, external CPU occupancy and any shared GPU."""

from contextlib import contextmanager
import math
import os
from pathlib import Path
import signal
import threading
import time

from harness import cpu_host, slots
from harness.common import read


def busy_jiffies(cores):
    wanted = {f"cpu{core}" for core in cores}
    counters = {}
    for line in Path("/proc/stat").read_text().splitlines():
        name, *values = line.split()
        if name in wanted:
            # user, nice, system, irq, softirq and steal. Guest time is already in user/nice.
            counters[name] = sum(int(values[i]) for i in (0, 1, 2, 5, 6, 7))
    if counters.keys() != wanted:
        raise RuntimeError("missing CPU counters for slot")
    return counters


def interference(start, end, usage_start, usage_end, elapsed, ticks):
    if (not start or start.keys() != end.keys() or any(end[c] < start[c] for c in start)
            or usage_end < usage_start or elapsed <= 0 or ticks <= 0):
        raise ValueError("invalid CPU accounting interval")
    busy = sum(end[c] - start[c] for c in start) / ticks
    usage = (usage_end - usage_start) / 1_000_000
    capacity = elapsed * len(start)
    # Retain the signed difference, including sub-tick sampling noise.
    return dict(start_jiffies=start, end_jiffies=end, ticks_per_second=ticks,
                start_usage_usec=usage_start, end_usage_usec=usage_end,
                elapsed_seconds=elapsed, capacity_seconds=capacity,
                busy_seconds=busy, container_seconds=usage,
                external_cpu_seconds=busy - usage, fraction=(busy - usage) / capacity)


def sample_gpu(stats, devices):
    timestamp = time.time()
    load = list(os.getloadavg())
    try:
        status = slots.gpu_status(timeout=stats["query_seconds"])
    except Exception as error:
        stats["error"] = dict(time=timestamp, load_average=load, message=str(error),
                              queries=getattr(error, "queries", []))
        raise
    if not devices or any(index not in status["gpus"] for index in devices):
        message = "requested GPU unavailable"
        stats["error"] = dict(time=timestamp, load_average=load, message=message, queries=status["queries"])
        raise RuntimeError(message)
    stats["samples"].append(dict(time=timestamp, load_average=load, **status))
    stats["count"] += 1
    stats["peak_load_average"] = [max(old, new) for old, new in zip(stats["peak_load_average"], load)]
    for index in devices:
        gpu = status["gpus"][index]
        for peak, field in (("peak_processes", "compute_processes"),
                            ("peak_memory_mib", "memory_used_mib"),
                            ("peak_utilization_percent", "utilization_percent")):
            stats[peak] = max(stats[peak], gpu[field])


@contextmanager
def monitor(report, profile, cpuset, interval, query_seconds, progress=None, pressure=None):
    """Run in a driver's main thread, between its starting and ending cgroup reads."""
    if type(interval) not in (int, float) or not math.isfinite(interval) or interval <= 0:
        raise ValueError("sampling interval must be finite and positive")
    cpu_only = report.get("mode") == "cpu" and report.get("gpu") == "none"
    if cpu_only != (profile["gpus"] == []):
        raise ValueError("GPU selection does not match the resource profile")
    if not cpu_only and (type(query_seconds) not in (int, float)
                         or not math.isfinite(query_seconds) or query_seconds <= 0):
        raise ValueError("GPU query timeout must be finite and positive")

    def check_dispatch():
        if pressure:
            pressure(report)
        elif cpu_only and "host_guard" in report:
            free = cpu_host.memory(report["host_guard"], 0)
            report["host_min_available_mib"] = min(report["host_min_available_mib"], free)
        if progress is not None:
            status = read(progress)
            if status["halted"]:
                raise RuntimeError("batch halted by dispatcher")
            if "lease_deadline" in status and time.monotonic() >= status["lease_deadline"]:
                raise RuntimeError("round lease no longer confirmed")

    check_dispatch()
    cores = slots._cores(cpuset)
    started = time.monotonic()
    before = busy_jiffies(cores)
    stats = None
    if not cpu_only:
        stats = dict(interval_seconds=interval, query_seconds=query_seconds, samples=[], count=0, peak_processes=0,
                     peak_memory_mib=0, peak_utilization_percent=0, peak_load_average=[0.0, 0.0, 0.0])
    report["gpu_sampling"] = stats
    if stats is not None:
        sample_gpu(stats, profile["gpus"])
    stopped = threading.Event()
    main = threading.get_ident()
    active = True
    failure = None

    def raise_failure():
        if stats is not None and "error" in stats:
            raise RuntimeError("GPU sampling failed") from failure
        raise failure

    def interrupt(*_):
        # Interrupt a model client blocked on its stdout, leaving SIGALRM to the adapter.
        if active and failure is not None:
            raise_failure()

    def sample_periodically():
        nonlocal failure
        target = started + interval
        try:
            while not stopped.wait(max(0, target - time.monotonic())):
                check_dispatch()
                if stats is not None:
                    sample_gpu(stats, profile["gpus"])
                target += interval
                if target < time.monotonic():
                    target = time.monotonic() + interval
        except Exception as error:
            failure = error
            signal.pthread_kill(main, signal.SIGUSR1)

    thread = threading.Thread(target=sample_periodically)
    previous = signal.signal(signal.SIGUSR1, interrupt)
    try:
        thread.start()
        try:
            yield stats
        finally:
            active = False
            stopped.set()
            after = busy_jiffies(cores)
            elapsed = time.monotonic() - started
            if "cgroup" in report:
                report["cpu_interference"] = interference(
                    before, after, report["cgroup_start"]["usage_usec"], report["cgroup"]["usage_usec"],
                    elapsed, os.sysconf("SC_CLK_TCK"))
    finally:
        active = False
        stopped.set()
        if thread.ident is not None:
            thread.join()
        signal.signal(signal.SIGUSR1, previous)
    if failure is not None:
        raise_failure()
    if "cpu_interference" not in report:
        raise RuntimeError("missing final cgroup counters")

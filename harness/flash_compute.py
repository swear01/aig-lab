"""Driver-owned compute leases span Docker exec and any surviving background jobs."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack
import ctypes
import os
from pathlib import Path
import select
import socket
import tempfile
import time

from bench import run
from harness import slots


@contextmanager
def tool(cfg):
    """The bridge holds this connection across one serialized Docker invocation."""
    if "compute_socket" not in cfg:
        yield
        return
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as call:
        call.settimeout(run.remaining(cfg["deadline"]))
        call.connect(cfg["compute_socket"])
        if call.recv(1) != b"+":
            raise RuntimeError("Flash compute request failed")
        yield


def pidfd(pid):
    # Some Python builds omit os.pidfd_open even on recent Linux hosts.
    if hasattr(os, "pidfd_open"):
        return os.pidfd_open(pid)
    fd = ctypes.CDLL(None, use_errno=True).pidfd_open(pid, 0)
    if fd < 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return fd


def background(group, init):
    """Watch one live descendant. Rescan on exit to include newly forked jobs."""
    procs = group / "cgroup.procs"
    while True:
        pids = set(map(int, procs.read_text().split()))
        if init not in pids:
            raise RuntimeError("Flash container stopped")
        pids.remove(init)
        if not pids:
            return None
        pid = next(iter(pids))
        try:
            fd = pidfd(pid)
        except ProcessLookupError:
            continue
        if str(pid) in procs.read_text().split():
            return fd
        os.close(fd)


class Compute:
    def __init__(self, batch, report, pool, docker, profile):
        self.batch, self.report, self.pool = batch, report, pool
        self.policy = batch["scheduling"]
        self.docker, self.profile = docker, profile
        self.idle = self.policy["idle_cpuset"]
        self.idle_profile = dict(profile, cpus=self.policy["idle_cpus"])
        self.current = self.idle
        self.lease = None
        self.entries = report["compute_leases"] = []

    def move(self, cpuset):
        cpus = self.idle_profile["cpus"] if cpuset == self.idle else self.profile["cpus"]
        run.checked([*self.docker, "update", "--cpuset-cpus", cpuset, "--cpus", str(cpus), self.name],
                    self.policy["update_seconds"])
        quota, period = map(int, (self.group / "cpu.max").read_text().split())
        actual = (self.group / "cpuset.cpus.effective").read_text().strip()
        if slots._cores(actual) != slots._cores(cpuset) or quota / period != cpus:
            raise RuntimeError("live Flash CPU limits differ from config")
        self.current = cpuset

    def acquire(self, stop, call):
        entry = dict(queued=time.monotonic(), granted=None, cpuset=None, background=False)
        self.entries.append(entry)
        self.lease = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.lease.connect(self.pool)
        ready, _, _ = select.select([stop, call, self.lease], [], [])
        if stop in ready or call in ready:
            self.release()
            return False
        cpuset = self.lease.recv(max(map(len, self.batch["cpusets"])) + 1).decode()
        if cpuset not in self.batch["cpusets"]:
            raise RuntimeError("invalid compute lease")
        entry.update(granted=time.monotonic(), cpuset=cpuset)
        self.move(cpuset)
        return True

    def release(self):
        if self.lease is not None:
            self.entries[-1]["released"] = time.monotonic()
            self.lease.close()
            self.lease = None

    def finish(self):
        """Keep busy cores leased through teardown so surviving jobs cannot overlap the next tenant."""
        self.release()
        self.report["queue_wait_seconds"] = sum(
            (r["granted"] if r["granted"] is not None else r["released"]) - r["queued"] for r in self.entries)
        self.report["compute_seconds"] = sum(
            r["released"] - r["granted"] for r in self.entries if r["granted"] is not None)

    def serve(self, listener, stop):
        while True:
            with ExitStack() as stack:
                watch = [stop, listener]
                if self.lease is not None:
                    job = background(self.group, self.init)
                    if job is None:
                        # Only PID 1 remains. A failed demotion stops this server before another call.
                        try:
                            self.move(self.idle)
                        finally:
                            self.release()
                    else:
                        self.entries[-1]["background"] = True
                        stack.callback(os.close, job)
                        watch.extend([job, self.lease])
                ready, _, _ = select.select(watch, [], [])
                if stop in ready:
                    return
                if self.lease in ready:
                    raise RuntimeError("Flash compute pool disconnected")
                if listener not in ready:
                    continue
                call, _ = listener.accept()
                stack.enter_context(call)
                if self.lease is None and not self.acquire(stop, call):
                    continue
                try:
                    call.sendall(b"+")
                except BrokenPipeError:
                    continue
                ready, _, _ = select.select([stop, call, self.lease], [], [])
                if stop in ready:
                    return
                if self.lease in ready:
                    raise RuntimeError("Flash compute pool disconnected")
                if call.recv(1):
                    raise RuntimeError("unexpected data on Flash tool socket")

    @contextmanager
    def serving(self, name, out, deadline):
        self.name = name
        self.init = run.container_state(self.docker, name, deadline)["Pid"]
        group = Path(f"/proc/{self.init}/cgroup").read_text().strip().split("0::/", 1)
        if len(group) != 2 or group[0] or not group[1]:
            raise RuntimeError("expected a private cgroup v2 container")
        self.group = Path("/sys/fs/cgroup") / group[1]
        with ExitStack() as stack:
            directory = stack.enter_context(tempfile.TemporaryDirectory(dir=slots.LOCK_ROOT))
            path = str(Path(directory) / "exec")
            listener = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET))
            listener.bind(path)
            listener.listen()
            stop, wake = map(stack.enter_context, socket.socketpair())
            executor = stack.enter_context(ThreadPoolExecutor(max_workers=1))
            task = executor.submit(self.serve, listener, stop)

            def failed(result):
                if result.exception() is not None:
                    with (out / "infra_error").open("a") as log:
                        print("Flash scheduler:", result.exception(), file=log)
                    listener.close()

            task.add_done_callback(failed)
            try:
                yield path
            finally:
                wake.close()
                task.result()
                self.report["final_cpuset"] = self.current

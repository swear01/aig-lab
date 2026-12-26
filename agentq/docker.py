"""Container backend: the Docker HTTP API, also served by Podman, plus the host's cgroup files."""

import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import time
from urllib.parse import quote

API = "/v1.41"
RESULTS = "/agentq"
MIB = 1 << 20
# PID 1 outlives `kill -9 -1` and reaps orphans. Its short sleep is not counted as task work.
IDLE = "while :; do sleep 2 & wait $!; done"
# mkdir makes the start happen at most once, so recovery may issue it again.
# The code file gets its space first, so output that fills the results directory cannot lose the exit code.
START = ('umask 077; mkdir "$0" 2>/dev/null || exit 97; echo $$ >"$0/pid"; echo "    " >"$0/tmp"; "$@" >"$0/out" 2>&1 </dev/null; c=$?; '
         'echo $c 1<>"$0/tmp" && mv "$0/tmp" "$0/code"; exit $c')
# A second look covers the instant between mkdir and the pid file.
PROBE = ('for i in 1 2; do if [ -f "$0/code" ]; then echo done $(cat "$0/code"); exit; '
         'elif [ -f "$0/pid" ] && kill -0 $(cat "$0/pid") 2>/dev/null; then echo running; exit; '
         'elif [ ! -d "$0" ]; then echo absent; exit; fi; sleep 0.2; done; echo lost')
FETCH = '[ -f "$0/out" ] || exit 0; wc -c <"$0/out" && head -c "$1" "$0/out"'
KILL_JOB = ('for e in /proc/[0-9]*/environ; do p=${e#/proc/}; p=${p%/environ}; '
            '[ "$p" = $$ ] || { tr "\\0" "\\n" <"$e" | grep -qx "AGENTQ_JOB=$0" && kill -9 "$p"; } 2>/dev/null; '
            'done; true')


class BackendError(RuntimeError):
    pass


class Gone(BackendError):
    """The container no longer runs."""


class _Connection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("docker", timeout=30)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


class Docker:
    def __init__(self, cfg, instance, sock="/var/run/docker.sock"):
        self.cfg, self.instance, self.sock = cfg, instance, sock
        self.cgroups, self.version = {}, V2

    def call(self, method, path, body=None, ok=(200, 201, 204, 304), raw=False):
        conn = _Connection(self.sock)
        try:
            data = None if body is None else json.dumps(body)
            conn.request(method, API + path, data, {"Content-Type": "application/json"})
            response = conn.getresponse()
            payload = response.read()
        except (OSError, http.client.HTTPException) as error:
            raise BackendError(f"{method} {path}: {error}") from error
        finally:
            conn.close()
        if response.status not in ok:
            text = payload.decode(errors="replace")[:300]
            # A runtime can lose the record of one exec while the container is fine.
            lost = response.status == 404 and path.startswith("/containers/")
            kind = Gone if lost or "is not running" in text else BackendError
            raise kind(f"{method} {path}: {response.status} {text}")
        return payload if raw else json.loads(payload) if payload.strip() else None

    def check(self):
        """Choose the cgroup version. Version 1 needs a rootful Podman and a root broker."""
        version = str(self.call("GET", "/info").get("CgroupVersion"))
        if version not in ("1", "2"):
            raise BackendError(f"unknown cgroup version {version}")
        self.version = V2 if version == "2" else V1
        if self.version is V1 and os.geteuid() != 0:
            raise BackendError("cgroup v1 limits need root")
        if self.version is V1 and not all(Path("/sys/fs/cgroup", name).is_dir()
                                             for name in ("memory", "cpu", "cpuacct", "freezer")):
            raise BackendError("cgroup v1 needs the memory, cpu, cpuacct and freezer controllers")
        if self.version is V1 and not Path("/sys/fs/cgroup/memory/memory.memsw.limit_in_bytes").exists():
            raise BackendError("cgroup v1 needs swap accounting, or a job could swap instead of stopping at its limit")
        missing = _cpus(self.cfg["container"]["cpuset"]) - _cpus(Path("/sys/devices/system/cpu/online").read_text())
        if missing:
            raise BackendError(f"container.cpuset names CPUs that are not online: {sorted(missing)}")
        for image in self.cfg["images"].values():
            self.call("GET", f"/images/{image}/json")

    def name(self, task):
        return f"agentq-{self.instance}-{task}"

    def create(self, task, image, limit_mib):
        """Create and start the container. Safe to repeat until the first job, because a leftover is replaced."""
        box = self.cfg["container"]
        sizes = {**box["tmpfs_mib"], RESULTS: box["results_mib"]}
        host = dict(NetworkMode="none", ReadonlyRootfs=True, CapDrop=["ALL"], SecurityOpt=["no-new-privileges"],
                    PidsLimit=box["pids"], CpusetCpus=box["cpuset"], ShmSize=box["shm_mib"] * MIB,
                    Memory=int(limit_mib * MIB), MemorySwap=int(limit_mib * MIB), OomScoreAdj=1000,
                    LogConfig={"Type": "none"}, CgroupParent=box["slice"] or "",
                    Tmpfs={path: f"size={size}m,mode=1777,exec,nosuid,nodev"
                           for path, size in sizes.items()})
        body = dict(Image=self.cfg["images"][image], Entrypoint=["sh", "-c", IDLE], Cmd=[], User=box["user"],
                    WorkingDir=next(iter(box["tmpfs_mib"]), "/"), Labels={"agentq.instance": self.instance},
                    StopTimeout=0,  # Podman's forced removal first waits this long; PID 1 ignores SIGTERM.
                    HostConfig=host)
        self.remove(task)
        self.call("POST", f"/containers/create?name={quote(self.name(task))}", body)
        self.call("POST", f"/containers/{self.name(task)}/start")

    def remove(self, task):
        if self.version is V1:
            try:
                self.freeze(task, False)  # A frozen v1 cgroup cannot act on SIGKILL.
            except Gone:
                pass
        self.cgroups.pop(task, None)  # A new container of this name gets another cgroup.
        self.call("DELETE", f"/containers/{self.name(task)}?force=true&v=true", ok=(204, 404))

    def names(self):
        query = quote(json.dumps({"label": [f"agentq.instance={self.instance}"]}))
        prefix = f"/agentq-{self.instance}-"
        return {item["Names"][0].removeprefix(prefix)
                for item in self.call("GET", f"/containers/json?all=true&filters={query}")}

    def paused(self, task):
        state = self.call("GET", f"/containers/{self.name(task)}/json")["State"]
        if not state["Running"]:
            raise Gone(f"container of {task} is not running")
        return state["Paused"]

    def freeze(self, task, on):
        if self.version is V1:
            try:
                return self._cgroup(task)[1].freeze(on)
            except OSError as error:
                self.cgroups.pop(task, None)
                raise Gone(f"container of {task} has no cgroup") from error
        if self.paused(task) != on:
            self.call("POST", f"/containers/{self.name(task)}/{'pause' if on else 'unpause'}")

    def limit(self, task, mib, cpus, weight):
        size = int(mib * MIB)
        if self.version is V1:
            try:
                return self._cgroup(task)[1].limit(size, cpus, weight)
            except OSError as error:
                raise BackendError(f"cgroup limit of {task}: {error}") from error
        self.call("POST", f"/containers/{self.name(task)}/update",
                  dict(Memory=size, MemorySwap=size, CpuPeriod=100000, CpuQuota=int(cpus * 100000), CpuShares=weight))

    def start(self, task, job, argv, env):
        body = dict(Cmd=["sh", "-c", START, f"{RESULTS}/{job}", *argv],
                    Env=[f"{key}={value}" for key, value in env.items()])
        run = self.call("POST", f"/containers/{self.name(task)}/exec", body)["Id"]
        self.call("POST", f"/exec/{run}/start", {"Detach": True})
        return run

    def poll(self, task, job, run):
        """Return ("running"|"done"|"lost"|"absent", exit code or None)."""
        if run:
            try:
                state = self.call("GET", f"/exec/{run}/json")
                if state["Running"] or state["ExitCode"] is None:
                    return "running", None
                if state["ExitCode"] != 97:  # 97 may mean that an earlier start won.
                    return "done", state["ExitCode"]
            except BackendError:
                pass  # The files in the container tell the state too.
        words = self.shell(task, PROBE, f"{RESULTS}/{job}").decode().split()
        if words in (["running"], ["lost"], ["absent"]):
            return words[0], None
        if len(words) == 2 and words[0] == "done" and words[1].isdigit():
            return "done", int(words[1])
        raise BackendError(f"unreadable state of job {job}: {words}")

    def output(self, task, job, limit):
        data = self.shell(task, FETCH, f"{RESULTS}/{job}", str(limit))
        size, _, text = data.partition(b"\n")
        return text, int(size or 0) > limit

    def forget(self, task, job):
        self.shell(task, 'rm -rf "$0"', f"{RESULTS}/{job}")

    def kill(self, task, job=None):
        """Kill one job by its inherited marker, or everything in the container."""
        self.shell(task, KILL_JOB if job else "kill -9 -1; true", str(job or "sh"))

    def shell(self, task, script, *args):
        run = self.call("POST", f"/containers/{self.name(task)}/exec",
                        dict(Cmd=["sh", "-c", script, *args], AttachStdout=True, AttachStderr=True))["Id"]
        data, out = self.call("POST", f"/exec/{run}/start", {"Detach": False, "Tty": False}, raw=True), b""
        end = time.monotonic() + 5
        while (state := self.call("GET", f"/exec/{run}/json"))["Running"] or state["ExitCode"] is None:
            if time.monotonic() > end:
                raise BackendError("a helper command did not end")
            time.sleep(0.01)
        if state["ExitCode"]:
            raise BackendError(f"a helper command failed with exit code {state['ExitCode']}")
        while len(data) >= 8:
            size = int.from_bytes(data[4:8], "big")
            if data[0] == 1:
                out += data[8:8 + size]
            data = data[8 + size:]
        return out

    def _cgroup(self, task):
        if task not in self.cgroups:
            state = self.call("GET", f"/containers/{self.name(task)}/json")["State"]
            if not state["Running"]:
                raise Gone(f"container of {task} is not running")
            self.cgroups[task] = state["Pid"], self.version(state["Pid"])
        return self.cgroups[task]

    def sample(self, task):
        """Read CPU seconds, MiB in use, peak MiB, OOM kills and the number of task processes."""
        try:
            init, group = self._cgroup(task)
            cpu, usage, peak, oom, pids = group.read()
            return dict(cpu=cpu, usage=max(0, usage) / MIB, peak=peak / MIB, oom=oom, procs=_work(init, pids))
        except OSError as error:
            self.cgroups.pop(task, None)
            raise Gone(f"container of {task} has no cgroup") from error


class V2:
    def __init__(self, pid):
        self.path = Path("/sys/fs/cgroup" + Path(f"/proc/{pid}/cgroup").read_text().strip().split("::", 1)[1])

    def read(self):
        stat = _pairs(self.path / "memory.stat")
        usage = int((self.path / "memory.current").read_text()) - stat["active_file"] - stat["inactive_file"]
        try:
            peak = int((self.path / "memory.peak").read_text())
        except FileNotFoundError:  # Before Linux 5.19. The broker keeps the largest sample.
            peak = max(0, usage)
        return (_pairs(self.path / "cpu.stat")["usage_usec"] / 1e6, usage, peak,
                _pairs(self.path / "memory.events")["oom_kill"],
                (self.path / "cgroup.procs").read_text().split())


class V1:
    """Separate controllers. Podman 4 has no Docker-compatible update call, so limits are written directly as root."""

    def __init__(self, pid):
        self.path = {}
        for line in Path(f"/proc/{pid}/cgroup").read_text().splitlines():
            _, names, path = line.split(":", 2)
            for name in names.split(","):
                # Controllers mounted together, such as cpu,cpuacct, also have a link for each name.
                self.path[name] = Path(f"/sys/fs/cgroup/{name}{path}")

    def read(self):
        memory = self.path["memory"]
        stat = _pairs(memory / "memory.stat")
        return (int((self.path["cpuacct"] / "cpuacct.usage").read_text()) / 1e9,
                int((memory / "memory.usage_in_bytes").read_text())
                - stat["total_active_file"] - stat["total_inactive_file"],
                int((memory / "memory.max_usage_in_bytes").read_text()), _pairs(memory / "memory.oom_control")["oom_kill"],
                (memory / "cgroup.procs").read_text().split())

    def freeze(self, on):
        """runc gives up within milliseconds, but a process held back by its CPU quota needs longer to stop."""
        state, wanted, end = self.path["freezer"] / "freezer.state", "FROZEN" if on else "THAWED", time.monotonic() + 5
        while state.read_text().strip() != wanted:
            if time.monotonic() > end:
                raise BackendError(f"the container did not become {wanted}")
            state.write_text(wanted)  # Repeating it also catches processes that started meanwhile.
            time.sleep(0.005)

    def limit(self, size, cpus, weight):
        memory, cpu = self.path["memory"], self.path["cpu"]
        both = [memory / "memory.limit_in_bytes", memory / "memory.memsw.limit_in_bytes"]
        # RAM may never exceed RAM plus swap, so the order depends on the direction.
        for path in both if size < int(both[1].read_text()) else both[::-1]:
            path.write_text(str(size))
        (cpu / "cpu.cfs_period_us").write_text("100000")
        (cpu / "cpu.cfs_quota_us").write_text(str(int(cpus * 100000)))
        (cpu / "cpu.shares").write_text(str(weight))


def _pairs(path):
    return {key: int(value) for key, value in (line.split() for line in path.read_text().splitlines())}


def _cpus(text):
    """Parse a CPU list such as 0-3,8."""
    ranges = (part.split("-") for part in text.strip().split(","))
    return {cpu for ends in ranges for cpu in range(int(ends[0]), int(ends[-1]) + 1)}


def _work(init, pids):
    """Count processes other than PID 1 and its one idle sleep."""
    count, idle = 0, False
    try:
        loop = Path(f"/proc/{init}/cmdline").read_bytes()  # Its fork shows this until it becomes the sleep.
    except OSError:
        return 0
    for pid in map(int, pids):
        if pid == init:
            continue
        try:
            fields = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()
            line = Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            continue
        if fields[0] == b"Z":
            continue
        if not idle and int(fields[1]) == init and line in (b"sleep\0002\0", loop):
            idle = True
            continue
        count += 1
    return count


def cpu_time(cpuset):
    """Busy and total CPU time of these CPUs since boot, in clock ticks. Two readings give the use between them."""
    names, busy, total = {f"cpu{cpu}" for cpu in _cpus(cpuset)}, 0, 0
    for line in Path("/proc/stat").read_text().splitlines():
        name, *ticks = line.split()
        if name in names:
            ticks = list(map(int, ticks[:8]))  # Guest time is already part of user time.
            total += sum(ticks)
            busy += sum(ticks) - ticks[3] - ticks[4]
    return dict(busy=busy, total=total)


def host(path):
    """Available RAM in MiB, memory pressure if the kernel reports it, and free disk in MiB."""
    lines = Path("/proc/meminfo").read_text().splitlines()
    available = next(int(line.split()[1]) for line in lines if line.startswith("MemAvailable:")) / 1024
    try:
        psi = float(Path("/proc/pressure/memory").read_text().split("avg10=", 1)[1].split()[0])
    except OSError:
        psi = None
    return dict(available=available, psi=psi, disk=shutil.disk_usage(os.fspath(path)).free / MIB)

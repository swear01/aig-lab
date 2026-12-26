"""End-to-end tests with real containers and a real broker process. Small on purpose; no model is involved."""

import http.server
import json
import os
from pathlib import Path
import signal
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from agentq.client import Client, Rejected
from agentq.docker import BackendError, Docker, Gone

ROOT = Path(__file__).resolve().parents[1]
CFG = json.loads((ROOT / "configs/agentq/smoke.json").read_text())
BURN = "import sys,time\nwhile time.process_time()<float(sys.argv[1]): pass"


def ready():
    try:
        docker = Docker(CFG, "probe")
        docker.check()
        docker.call("GET", f"/images/{CFG['images']['python']}/json")
        return True
    except BackendError:
        return False


class ErrorTests(unittest.TestCase):
    def test_a_lost_exec_record_is_not_a_lost_container(self):
        class Runtime(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(404)
                self.end_headers()

            def address_string(self):
                return ""

            def log_message(self, *_):
                pass

        with tempfile.TemporaryDirectory() as root:
            server = socketserver.UnixStreamServer(f"{root}/sock", Runtime)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            docker = Docker(CFG, "probe", f"{root}/sock")
            with self.assertRaises(BackendError) as caught:
                docker.call("GET", "/exec/1/json")
            self.assertNotIsInstance(caught.exception, Gone)
            with self.assertRaises(Gone):
                docker.call("GET", "/containers/1/json")
            docker.shell = lambda *_: b"done 3"
            self.assertEqual(docker.poll("a", "1", "1"), ("done", 3))

    def test_task_folders_may_run_programs_with_every_runtime(self):
        docker, seen = Docker(CFG, "probe"), []
        docker.call = lambda method, path, body=None, **_: seen.append(body)
        docker.create("a", "python", 64)
        tmpfs = next(body for body in seen if body)["HostConfig"]["Tmpfs"]  # Docker adds noexec unless told otherwise.
        self.assertTrue(all("exec" in options.split(",") for options in tmpfs.values()), tmpfs)


@unittest.skipUnless(ready(), "needs local Docker with cgroup v2 and python:3.12-slim")
class DockerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        cfg = json.loads(json.dumps(CFG))
        cfg["container"]["cpuset"] = ",".join(map(str, sorted(os.sched_getaffinity(0))[:2]))
        (self.root / "config.json").write_text(json.dumps(cfg))
        self.client, self.broker = Client(self.root / "sock"), None
        self.addCleanup(self.clean)
        self.boot()

    def boot(self):
        with open(self.root / "log", "a") as log:
            self.broker = subprocess.Popen(
                ["nice", sys.executable, "-m", "agentq", "--config", self.root / "config.json",
                 "--state", self.root / "state", "--socket", self.root / "sock"], cwd=ROOT, stderr=log)
        self.until(lambda: self.client.call("GET", "/status")["admitting"])

    def clean(self):
        try:
            instance = self.client.call("GET", "/status")["instance"]
        except OSError:
            self.boot()
            instance = self.client.call("GET", "/status")["instance"]
        self.broker.terminate()
        self.broker.wait(20)
        docker = Docker(CFG, instance)
        for task in docker.names():
            docker.remove(task)

    def until(self, test, seconds=20):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                if test():
                    return
            except (OSError, Rejected):
                pass
            time.sleep(0.05)
        self.fail("condition was not reached\n" + (self.root / "log").read_text()[-2000:])

    def open(self, *tasks):
        for task in tasks:
            self.client.call("POST", "/tasks", id=task, image="python")

    def state(self, task):
        return self.client.call("GET", f"/tasks/{task}")

    def test_output_exit_code_and_isolation(self):
        self.open("a")
        out = self.client.run("a", "1", ["sh", "-c", "echo $AGENTQ_CPUS; id -u; ls /sys/class/net; touch /x; exit 5"])
        self.assertEqual((out["state"], out["exit"]), ("done", 5))
        self.assertEqual(out["output"].splitlines()[:3], ["1", "65534", "lo"])
        self.assertIn("Read-only", out["output"])
        out = self.client.run("a", "2", ["sh", "-c", "head -c 200000 /dev/zero | tr '\\0' x"])
        self.assertEqual((len(out["output"]), out["truncated"]), (CFG["service"]["output_bytes"], True))
        self.assertEqual(self.client.run("a", "3", ["sh", "-c", "exit 97"])["exit"], 97)
        with self.assertRaises(Rejected):
            self.client.call("POST", "/tasks/a/jobs", key="4", argv=["true"], surprise=1)
        self.assertEqual((self.root / "sock").stat().st_mode & 0o777, 0o600)

    def test_promotion_keeps_the_process_and_accounts_cpu(self):
        self.open("a", "b")
        argv = ["python3", "-c", "import os,sys;print(os.getpid());" + "exec(sys.argv[2])", "1.5", BURN]
        results = {}
        threads = [threading.Thread(target=lambda task=task: results.update({task: self.client.run(task, "1", argv)}))
                   for task in "ab"]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        for task in "ab":
            self.assertEqual((results[task]["state"], results[task]["exit"]), ("done", 0))
            self.assertEqual(len(results[task]["output"].split()), 1)
            out = self.client.call("POST", f"/tasks/{task}/finish")
            self.assertEqual([wait["lane"] for wait in out["waits"]][:2], ["light", "heavy"])
            self.assertAlmostEqual(out["cpu_seconds"], 1.5, delta=0.4)
        self.assertGreater(max(self.state(task)["queue_seconds"] for task in "ab"), 0.5)

    def test_memory_overrun_hits_one_task_only(self):
        self.open("a", "b")
        other = self.client.call("POST", "/tasks/b/jobs", key="1", argv=["sleep", "2"], background=True)
        out = self.client.run("a", "1", ["python3", "-c", "x = b'x' * (400 << 20)"])
        self.assertEqual(out["state"], "failed")
        self.assertIn("larger mem", out["reason"])
        self.assertEqual(self.client.run("a", "2", ["true"])["state"], "done")
        self.until(lambda: self.client.call("GET", f"/jobs/{other['id']}")["state"] == "done")

    def test_cancel_kills_descendants(self):
        self.open("a")
        job = self.client.call("POST", "/tasks/a/jobs", key="1", background=True,
                               argv=["sh", "-c", "setsid sleep 300 & (sleep 301 &) ; sleep 302"])["id"]
        self.until(lambda: self.client.call("GET", f"/jobs/{job}")["state"] == "running")
        time.sleep(0.3)
        start = time.monotonic()
        self.client.call("POST", f"/jobs/{job}/cancel")
        self.until(lambda: self.state("a")["lease"] == "idle", 5)
        self.assertLess(time.monotonic() - start, 5)
        self.assertEqual(self.client.call("GET", f"/jobs/{job}")["state"], "cancelled")

    def test_killed_broker_neither_repeats_nor_loses_work(self):
        self.open("a", "b")
        argv = ["python3", "-c", "import sys;open('/work/n','a').write('x');exec(sys.argv[2])", "1.2", BURN]
        jobs = [self.client.call("POST", f"/tasks/{task}/jobs", key="1", argv=argv, background=True)["id"] for task in "ab"]
        for delay in (0.02, 0.1, 0.3, 0.6, 0.9):
            time.sleep(delay)
            self.broker.send_signal(signal.SIGKILL)
            self.broker.wait()
            self.boot()
        for task, job in zip("ab", jobs):
            self.assertEqual(self.client.run(task, "1", argv, background=True)["id"], job)
            self.assertEqual(self.client.call("GET", f"/jobs/{job}")["state"], "done")
            self.assertEqual(self.client.run(task, "2", ["cat", "/work/n"])["output"], "x")

    def test_second_broker_is_refused(self):
        for state, sock in (("state", "other"), ("other", "sock")):
            run = subprocess.run([sys.executable, "-m", "agentq", "--config", self.root / "config.json", "--state",
                                  self.root / state, "--socket", self.root / sock], cwd=ROOT, capture_output=True, timeout=20)
            self.assertEqual(run.returncode, 1)
        self.assertTrue(self.client.call("GET", "/status")["admitting"])

    def test_unusable_configuration_is_refused_at_start(self):
        cfg = json.loads((self.root / "config.json").read_text())
        for section, value in (("images", {"python": "agentq-no-such-image"}),
                               ("container", cfg["container"] | {"cpuset": "99999"})):
            path = self.root / "bad.json"
            path.write_text(json.dumps(cfg | {section: value}))
            run = subprocess.run([sys.executable, "-m", "agentq", "--config", path, "--state", self.root / "bad",
                                  "--socket", self.root / "bad.sock"], cwd=ROOT, capture_output=True, text=True, timeout=20)
            self.assertEqual((run.returncode, "Traceback" in run.stderr), (1, False), run.stderr)

    def test_exit_code_survives_a_full_results_directory_and_a_lost_exec(self):
        docker = Docker(CFG, "full")
        self.addCleanup(docker.remove, "a")
        docker.create("a", "python", 64)
        docker.start("a", 1, ["sh", "-c", "head -c 9000000 /dev/zero; exit 7"], {})
        self.until(lambda: docker.poll("a", 1, None) == ("done", 7))
        self.assertEqual(docker.output("a", 1, 10), (b"\0" * 10, True))
        self.assertEqual(docker.poll("a", 2, None), ("absent", None))

    def test_containers_join_the_configured_slice(self):
        docker = Docker({**CFG, "container": {**CFG["container"], "slice": "agentqtest.slice"}}, "slice")
        docker.check()
        if docker.call("GET", "/info")["CgroupDriver"] != "systemd":
            self.skipTest("slices need the systemd cgroup driver")
        self.addCleanup(docker.remove, "a")
        docker.create("a", "python", 64)
        pid = docker.call("GET", f"/containers/{docker.name('a')}/json")["State"]["Pid"]
        self.assertIn("/agentqtest.slice/", Path(f"/proc/{pid}/cgroup").read_text())
        self.assertEqual(docker.sample("a")["procs"], 0)

    def test_leftover_container_is_replaced(self):
        docker = Docker(CFG, "again")
        self.addCleanup(docker.remove, "a")
        docker.create("a", "python", 64)
        docker.create("a", "python", 96)
        self.assertEqual(docker.call("GET", f"/containers/{docker.name('a')}/json")["HostConfig"]["Memory"], 96 << 20)

    def test_malformed_length_closes_the_connection(self):
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(10)
            sock.connect(str(self.root / "sock"))
            sock.sendall(b"POST /tasks HTTP/1.1\r\nHost: x\r\nContent-Length: x\r\n\r\nGET /status HTTP/1.1\r\nHost: x\r\n\r\n")
            data = b""
            while part := sock.recv(65536):
                data += part
        self.assertEqual(data.count(b"HTTP/1.1 "), 1)
        self.assertIn(b" 400 ", data)
        self.open("a")
        for method, path, body in (("GET", f"/jobs/{10 ** 30}", {}),
                                   ("POST", "/tasks/a/jobs", dict(key="1", argv=["true"], wait=10 ** 400))):
            with self.subTest(path), self.assertRaises(Rejected) as error:
                self.client.call(method, path, **body)
            self.assertEqual(error.exception.status, 400)

    def test_image_environment_and_short_client_timeout(self):
        self.open("a")
        out = Client(self.root / "sock", timeout=1).run("a", "1", ["sh", "-c", "sleep 1.5; echo $PYTHON_VERSION"])
        self.assertTrue(out["output"].startswith("3.12"))

    def test_orphaned_sleep_counts_as_work_until_it_ends(self):
        self.open("a")
        rename = "import ctypes,time;ctypes.CDLL(None).prctl(15,b'\\xff)\\xfe');time.sleep(3)"
        self.client.run("a", "1", ["sh", "-c", 'python3 -c "$0" & sleep 3 & exit 0', rename])
        time.sleep(0.5)
        self.assertEqual(self.state("a")["lease"], "light")
        self.until(lambda: self.state("a")["lease"] == "idle", 6)

    def test_replay(self):
        out = self.root / "replay.json"
        subprocess.run([sys.executable, "-m", "agentq.replay", "--socket", self.root / "sock", "--agents", "6",
                        "--scenario", ROOT / "configs/agentq/load-smoke.json", "--prefix", "r", "--out", out],
                       cwd=ROOT, check=True, capture_output=True, timeout=90)
        summary = json.loads(out.read_text())["summary"]
        self.assertEqual((summary["failed_calls"], summary["oom_kills"]), (0, 0))


if __name__ == "__main__":
    unittest.main()

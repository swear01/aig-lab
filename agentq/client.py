"""Minimal client for the broker socket."""

import http.client
import json
import socket


class Rejected(RuntimeError):
    def __init__(self, status, message):
        super().__init__(f"{status}: {message}")
        self.status = status


class Client:
    def __init__(self, path, timeout=60):
        self.path, self.timeout = str(path), timeout

    def call(self, method, path, **body):
        conn = http.client.HTTPConnection("agentq", timeout=self.timeout)
        conn.sock = socket.socket(socket.AF_UNIX)
        conn.sock.settimeout(self.timeout)
        try:
            conn.sock.connect(self.path)
            conn.request(method, path, json.dumps(body) if body else None)
            response = conn.getresponse()
            value = json.loads(response.read())
        finally:
            conn.close()
        if response.status != 200:
            raise Rejected(response.status, value["error"])
        return value

    def run(self, task, key, argv, **options):
        """Submit a job and hold until it ends, asking again whenever the broker's wait limit passes."""
        out = self.call("POST", f"/tasks/{task}/jobs", key=key, argv=argv, **{"wait": self.timeout / 2, **options})
        while out["state"] in ("queued", "starting", "running"):
            out = self.call("GET", f"/jobs/{out['id']}?wait={self.timeout / 2}")
        return out

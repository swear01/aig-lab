"""Minimal client for the broker socket."""

import http.client
import json
import socket
import time


class Rejected(RuntimeError):
    def __init__(self, status, message):
        super().__init__(f"{status}: {message}")
        self.status = status


class Client:
    def __init__(self, path, timeout=60, patience=0):
        """Keep asking for `patience` seconds while the broker is away. Every request is safe to repeat."""
        self.path, self.timeout, self.patience = str(path), timeout, patience

    def call(self, method, path, **body):
        end = time.monotonic() + self.patience
        while True:
            try:
                return self._call(method, path, body)
            except OSError:
                left = end - time.monotonic()
                if left <= 0:
                    raise
                time.sleep(min(0.5, left))

    def _call(self, method, path, body):
        conn = http.client.HTTPConnection("agentq", timeout=self.timeout)
        conn.sock = socket.socket(socket.AF_UNIX)
        conn.sock.settimeout(self.timeout)
        try:
            conn.sock.connect(self.path)
            conn.request(method, path, json.dumps(body) if body else None)
            response = conn.getresponse()
            value = json.loads(response.read())
        except http.client.HTTPException as error:  # The broker died while it was answering.
            raise ConnectionError(f"broken reply: {error!r}") from error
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

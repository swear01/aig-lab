"""HTTP over a private Unix socket. Reaching this socket means controlling the broker's containers."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
import re
import socket
from urllib.parse import parse_qs, urlsplit

from .broker import Refused

LIMIT = 4 << 20
ROUTES = [
    ("POST", r"/tasks", {"id", "image"}, set(), lambda b, a: b.open_task(a["id"], a["image"])),
    ("GET", r"/tasks/([^/]+)", set(), set(), lambda b, a, task: b.task(task)),
    ("POST", r"/tasks/([^/]+)/jobs", {"key", "argv"}, {"cpus", "mem", "background", "wait"}, lambda b, a, task: _submit(b, a, task)),
    ("POST", r"/tasks/([^/]+)/usage", {"active"}, set(), lambda b, a, task: b.model(task, a["active"])),
    ("POST", r"/tasks/([^/]+)/finish", set(), set(), lambda b, a, task: b.finish(task)),
    ("GET", r"/jobs/(\d+)", set(), {"wait"}, lambda b, a, job: b.wait(int(job), _seconds(a.get("wait", 0)))),
    ("POST", r"/jobs/(\d+)/cancel", set(), set(), lambda b, a, job: b.cancel(int(job))),
    ("GET", r"/status", set(), {"window"}, lambda b, a: b.status(_seconds(a.get("window", 0), "window"))),
]


def _seconds(value, name="wait"):
    try:
        value = None if isinstance(value, bool) else float(value)
    except (TypeError, ValueError):
        value = None
    if value is None or not 0 <= value < float("inf"):
        raise Refused(400, f"{name} must be a non-negative number of seconds")
    return value


def _submit(broker, args, task):
    wait = _seconds(args.pop("wait", 0 if args.get("background") else broker.cfg["service"]["wait_seconds"]))
    return broker.wait(broker.submit(task, **args), wait)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def handle_one(self):
        try:
            url = urlsplit(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 <= length <= LIMIT:
                self.close_connection = True
                raise Refused(413, "request is too large")
            body = self.rfile.read(length)
            for method, pattern, need, may, call in ROUTES:
                match = re.fullmatch(pattern, url.path)
                if not match or method != self.command:
                    continue
                args = json.loads(body) if body else {}
                if not isinstance(args, dict):
                    raise Refused(400, "body must be a JSON object")
                if method == "GET":
                    args = {key: values[-1] for key, values in parse_qs(url.query).items()}
                if not need <= args.keys() <= need | may:
                    raise Refused(400, f"fields: required {sorted(need)}, optional {sorted(may)}")
                return self.reply(200, call(self.server.broker, args, *match.groups()))
            raise Refused(404, "no such endpoint")
        except Refused as error:
            self.reply(error.status, {"error": str(error)})
        except (ValueError, OverflowError):
            self.close_connection = True  # The body may still be unread.
            self.reply(400, {"error": "malformed request"})
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True  # The job goes on; the client can ask again by key or id.
        except Exception:
            logging.getLogger("agentq").exception("request failed")
            self.reply(500, {"error": "internal error"})

    do_GET = do_POST = handle_one

    def reply(self, status, value):
        data = json.dumps(value).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def address_string(self):
        return "local"

    def log_message(self, *args):
        pass


class Server(ThreadingHTTPServer):
    address_family = socket.AF_UNIX
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, path, broker):
        self.broker = broker
        old = os.umask(0o177)
        try:
            super().__init__(path, Handler)
        finally:
            os.umask(old)

    def server_bind(self):
        try:
            os.unlink(self.server_address)  # The lock beside it proves that no other broker owns it.
        except FileNotFoundError:
            pass
        self.socket.bind(self.server_address)
        self.server_name, self.server_port = "agentq", 0

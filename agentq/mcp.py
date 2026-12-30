"""Stdio MCP front end: one agent's shell inside its task container.

A call is held until the job ends, so the model never polls. While it is held the task counts as waiting, not solving.
"""

import json
import os
import sys
import time
import uuid

from .client import Client, Rejected

LIVE = ("queued", "starting", "running")
TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool, "array": list}


def shell(client, task, args, hold, over=lambda: False, program="bash"):
    options = {name: args[name] for name in ("cpus", "mem", "background") if name in args}
    key = uuid.uuid4().hex  # Repeating the request with this key after a broker restart returns the same job.
    out = client.call("POST", f"/tasks/{task}/jobs", key=key, argv=[program, "-c", args["command"]], **options)
    return report(out) if args.get("background") else wait(client, out["id"], hold, over)


def wait(client, job, hold, over=lambda: False):
    """Hold until the job ends, the time is up, or `over` says that the agent must hear something else first."""
    end = time.monotonic() + hold
    while True:
        left = max(0, end - time.monotonic())
        out = client.call("GET", f"/jobs/{job}?wait={min(left, client.timeout / 2)}")
        if out["state"] not in LIVE or left <= 0 or over():
            return report(out)


def report(out):
    if out["state"] in LIVE:
        return f"Job {out['id']} is {'waiting for resources' if out['state'] == 'queued' else 'running'}. " \
               f"Call wait with job {out['id']} to get its result."
    head = f"exit code {out['exit']}" if out["state"] == "done" else f"{out['state']}: {out['reason']}"
    return head + "\n" + (out["output"] or "") + ("\n[output truncated]" if out["truncated"] else "")


def _fits(args, schema):
    kinds = schema["properties"]
    return isinstance(args, dict) and set(schema["required"]) <= set(args) <= set(kinds) and all(
        isinstance(value, TYPES[kinds[name]["type"]]) and (kinds[name]["type"] == "boolean" or not isinstance(value, bool))
        for name, value in args.items())


class UnknownMethod(Exception):
    pass


class Session:
    program = "bash"  # Runs the commands of the model.

    def __init__(self, client, task, text, calls, hold):
        self.client, self.task, self.text, self.calls, self.hold, self.used = client, task, text, calls, hold, 0

    def tools(self):
        number = {"type": "number"}
        shell = dict(command={"type": "string"}, cpus=number, mem=number, background={"type": "boolean"})
        return [dict(name=name, description=self.text[name],
                     inputSchema=dict(type="object", properties=fields, required=need, additionalProperties=False))
                for name, fields, need in (("shell", shell, ["command"]), ("wait", {"job": {"type": "integer"}}, ["job"]))]

    def call(self, name, args):
        self.used += 1
        if self.used > self.calls + self.text["grace_calls"]:
            return self.text["closed"]
        out = self.held(name, args)
        return out + ("\n" + self.text["wrap_up"] if self.used == self.calls else "")

    def held(self, name, args):
        """Use a tool. Meanwhile the task does not count as asking the model."""
        self.client.call("POST", f"/tasks/{self.task}/usage", active=False)
        try:
            return self.act(name, args)
        except Rejected as error:
            return f"refused: {error}"
        finally:
            try:
                self.client.call("POST", f"/tasks/{self.task}/usage", active=True)
            except (OSError, Rejected) as error:
                print(f"agentq: {error!r}", file=sys.stderr)  # The result matters more than the clock.

    def act(self, name, args):
        if name == "shell":
            return shell(self.client, self.task, args, self.hold, self.over, self.program)
        if self.client.call("GET", f"/jobs/{args['job']}")["task"] != self.task:
            return "no such job"
        return wait(self.client, args["job"], self.hold, self.over)

    def over(self):
        """Whether a held call must return early."""
        return False

    def handle(self, method, params):
        if method == "initialize":
            return dict(protocolVersion=params.get("protocolVersion", "2025-06-18"), capabilities={"tools": {}},
                        serverInfo=dict(name="agentq", version="1"))
        if method == "ping":
            return {}
        if method == "tools/list":
            return dict(tools=self.tools())
        if method == "tools/call":
            fields = {tool["name"]: tool["inputSchema"] for tool in self.tools()}
            name, args = params.get("name"), params.get("arguments") or {}
            if name not in fields or not _fits(args, fields[name]):
                return dict(isError=True, content=[dict(type="text", text="unknown tool or arguments")])
            return dict(content=[dict(type="text", text=self.call(name, args))])
        raise UnknownMethod(method)


def main():
    env = os.environ
    serve(Session(Client(env["AGENTQ_SOCKET"], patience=60), env["AGENTQ_TASK"], json.loads(env["AGENTQ_TOOLS"]),
                  int(env["AGENTQ_CALLS"]), float(env["AGENTQ_HOLD"])))


def serve(session):
    for line in sys.stdin:
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            print(json.dumps(dict(jsonrpc="2.0", id=None, error=dict(code=-32700, message="Parse error"))), flush=True)
            continue
        if not isinstance(msg, dict) or "id" not in msg:
            continue
        reply = dict(jsonrpc="2.0", id=msg["id"])
        try:
            reply["result"] = session.handle(msg["method"], msg.get("params") or {})
        except UnknownMethod:
            reply["error"] = dict(code=-32601, message="Method not found")
        except Exception as error:
            print(f"agentq: {error!r}", file=sys.stderr)
            reply["error"] = dict(code=-32603, message="Tool service is unavailable")
        print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    main()

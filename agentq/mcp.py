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


def shell(client, task, args, hold):
    options = {name: args[name] for name in ("cpus", "mem", "background") if name in args}
    key = uuid.uuid4().hex  # Repeating the request with this key after a broker restart returns the same job.
    out = client.call("POST", f"/tasks/{task}/jobs", key=key, argv=["sh", "-c", args["command"]], **options)
    return report(out) if args.get("background") else wait(client, out["id"], hold)


def wait(client, job, hold):
    end = time.monotonic() + hold
    while True:
        left = max(0, end - time.monotonic())
        out = client.call("GET", f"/jobs/{job}?wait={min(left, client.timeout / 2)}")
        if out["state"] not in LIVE or left <= 0:
            return report(out)


def report(out):
    if out["state"] in LIVE:
        return f"Job {out['id']} is {'waiting for resources' if out['state'] == 'queued' else 'running'}. " \
               f"Call wait with job {out['id']} to get its result."
    head = f"exit code {out['exit']}" if out["state"] == "done" else f"{out['state']}: {out['reason']}"
    return head + "\n" + (out["output"] or "") + ("\n[output truncated]" if out["truncated"] else "")


class UnknownMethod(Exception):
    pass


class Session:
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
        self.client.call("POST", f"/tasks/{self.task}/usage", active=False)
        try:
            if name == "shell":
                out = shell(self.client, self.task, args, self.hold)
            else:
                if self.client.call("GET", f"/jobs/{args['job']}")["task"] != self.task:
                    return "no such job"
                out = wait(self.client, args["job"], self.hold)
        except Rejected as error:
            out = f"refused: {error}"
        finally:
            try:
                self.client.call("POST", f"/tasks/{self.task}/usage", active=True)
            except (OSError, Rejected) as error:
                print(f"agentq: {error!r}", file=sys.stderr)  # The result matters more than the clock.
        return out + ("\n" + self.text["wrap_up"] if self.used == self.calls else "")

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
            if name not in fields or not isinstance(args, dict) or not set(fields[name]["required"]) <= set(args) <= set(fields[name]["properties"]) \
                    or name == "shell" and not isinstance(args["command"], str) \
                    or name == "wait" and type(args["job"]) is not int:
                return dict(isError=True, content=[dict(type="text", text="unknown tool or arguments")])
            return dict(content=[dict(type="text", text=self.call(name, args))])
        raise UnknownMethod(method)


def main():
    env = os.environ
    session = Session(Client(env["AGENTQ_SOCKET"], patience=60), env["AGENTQ_TASK"], json.loads(env["AGENTQ_TOOLS"]),
                      int(env["AGENTQ_CALLS"]), float(env["AGENTQ_HOLD"]))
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

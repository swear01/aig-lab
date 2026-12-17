"""Stdio MCP front end to the trusted benchmark bridge."""
import json
import os
from pathlib import Path
import subprocess
import sys

TOOLS = {
    "run_python": ("code", "Run Python in the offline /work directory. Files persist. Returns stdout and stderr."),
    "submit": ("code", "Run Python in /work. Print one ASCII AIGER on stdout for independent checking. Returns equivalence, AND count, depth or counterexample."),
}
FIELDS = json.loads(os.environ["AIG_FIELDS"])
if FIELDS and os.environ["AIG_CHILD"] == "0":
    TOOLS["delegate"] = ("task", os.environ["AIG_DELEGATE"])


def fields(name):
    return FIELDS if name == "delegate" else ("code",)


def manifest():
    return [
        {"name": name, "description": description, "inputSchema": {
            "type": "object", "properties": {field: {"type": "string"} for field in fields(name)},
            "required": [arg], "additionalProperties": False}}
        for name, (arg, description) in TOOLS.items()
    ]


def call(params):
    name = params.get("name")
    args = params.get("arguments")
    if name not in TOOLS or not isinstance(args, dict):
        raise ValueError
    arg, _ = TOOLS[name]
    if arg not in args or set(args) - set(fields(name)) or not all(isinstance(v, str) for v in args.values()):
        raise ValueError
    request = json.dumps({"name": name, "arguments": args}) + "\n"
    try:
        proc = subprocess.run(
            [os.environ["AIG_PYTHON"], os.environ["AIG_BRIDGE"]],
            input=request.encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            check=True,
        )
    except (OSError, KeyError, subprocess.SubprocessError):
        with (Path(os.environ["AIG_OUT"]) / "infra_error").open("a") as log:
            print("MCP bridge failed", file=log)
        return {"isError": True, "content": [{"type": "text", "text": "Tool execution failed."}]}
    return {"content": [{"type": "text", "text": proc.stdout.decode(errors="replace")}]}


def handle(msg):
    method = msg.get("method")
    params = msg.get("params", {})
    if not isinstance(params, dict):
        raise ValueError
    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25") else "2025-11-25"
        return {"protocolVersion": version, "capabilities": {"tools": {}},
                "serverInfo": {"name": "aig", "version": "1.0.0"}}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": manifest()}
    if method == "tools/call":
        return call(params)
    raise LookupError


for line in sys.stdin.buffer:
    reply = {"jsonrpc": "2.0", "id": None}
    try:
        msg = json.loads(line)
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            raise ValueError
        if "id" not in msg:
            continue
        reply["id"] = msg["id"]
        reply["result"] = handle(msg)
    except json.JSONDecodeError:
        reply["error"] = {"code": -32700, "message": "Parse error"}
    except LookupError:
        reply["error"] = {"code": -32601, "message": "Method not found"}
    except (TypeError, ValueError):
        reply["error"] = {"code": -32602, "message": "Invalid parameters"}
    except Exception:
        reply["error"] = {"code": -32603, "message": "Internal error"}
    print(json.dumps(reply), flush=True)

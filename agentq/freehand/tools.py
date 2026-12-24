"""Stdio MCP front end of a Freehand task: a shell in its container, and submissions that this host verifies.

The runner writes the state of the budget to a file. The model hears of a limit in the next tool result.
"""

import base64
import hashlib
import json
import os
from pathlib import Path
import time
import uuid
import zlib

from bench.verify import verify

from ..client import Client
from ..mcp import Session, serve

FILES, BYTES = 64, 8 << 20  # Bounds of one submission; the second is the verifier's own.
# Prints the length and a slice of a packed {path: bytes}. The same files always give the same text.
READ = """
import base64, glob, json, os, sys, zlib
at, size, most, room, *names = sys.argv[1:]
found = {}
for name in names:
    for path in sorted(glob.glob(name)) or [name]:
        with open(path, "rb") as file:
            data = file.read(int(room) + 1)
        room = int(room) - len(data)
        found[path] = base64.b64encode(data).decode()
        if room < 0 or len(found) > int(most):
            sys.exit("too many or too large files; submit fewer at once")
text = base64.b64encode(zlib.compress(json.dumps(found).encode(), 9)).decode()
print(len(text), text[int(at):int(at) + int(size)])
"""


def front(points, limit):
    """The points [depth, ANDs] within the limit that no other one beats, shallowest first."""
    best = []
    for depth, ands in sorted(map(tuple, points)):
        if depth <= limit and (not best or ands < best[-1][1]):
            best.append((depth, ands))
    return best


class Tools(Session):
    def __init__(self, client, task, text, hold, out, case, chunk, seconds):
        """`chunk` is how much output of a job to ask for, and `seconds` the CPU limit of a process without budget."""
        super().__init__(client, task, text, 0, hold)
        self.out, self.case, self.chunk, self.seconds = out, case, chunk, seconds
        self.truth = (out / "truth").read_bytes()
        self.points, self.told, self.after = [], set(), 0

    def tools(self):
        paths = {"type": "array", "items": {"type": "string"}, "minItems": 1}
        return super().tools() + [dict(name="submit", description=self.text["submit"], inputSchema=dict(
            type="object", properties=dict(paths=paths), required=["paths"], additionalProperties=False))]

    def budget(self):
        return json.loads((self.out / "budget.json").read_text())

    def call(self, name, args):
        budget = self.budget()
        if "wrap_up" in self.told:
            self.after += 1
            if self.after > self.text["grace_calls"]:
                return self.text["closed"]
        if budget["compute"] and name == "shell":
            # Only small work from now on, and none that asks for a heavy slot.
            args = dict(command=f"ulimit -t {self.seconds}\n{args['command']}") | \
                {key: args[key] for key in ("background",) if key in args}
        out = self.held(name, args)
        budget = self.budget()
        for text, due in (("compute", budget["compute"]), ("wrap_up", budget["stop"])):
            if due and text not in self.told:
                self.told.add(text)
                out += "\n\n" + self.text[text]
        return out

    def over(self):
        """Do not hold the model past its limit, but only once: afterwards it may wait for its last results."""
        return bool(self.budget()["stop"]) and "wrap_up" not in self.told

    def act(self, name, args):
        return self.submit(args["paths"]) if name == "submit" else super().act(name, args)

    def submit(self, paths):
        if not paths or not all(isinstance(path, str) and path and "\0" not in path for path in paths):
            return "paths must be a list of file names"
        text, size = "", None
        while size is None or len(text) < size:
            out = self.client.run(self.task, uuid.uuid4().hex, ["python3", "-c", READ, str(len(text)), str(self.chunk),
                                                              str(FILES), str(BYTES), *paths])
            if out["state"] != "done" or out["exit"]:
                return "could not read the files: " + ((out["output"] or "").strip().split("\n")[-1] or str(out["reason"]))
            total, part = out["output"].split()
            if size not in (None, int(total)):
                return "a file changed while it was read; submit again"
            size, text = int(total), text + part
        try:
            found = json.loads(zlib.decompress(base64.b64decode(text)))
        except (ValueError, zlib.error):
            return "a file changed while it was read; submit again"
        lines = [f"{path}: {self.check(path, base64.b64decode(data))}" for path, data in found.items()]
        best = ", ".join(f"depth {depth}: {ands}" for depth, ands in front(self.points, self.case["depth"]))
        return "\n".join([*lines, f"Your submitted trade-offs (ANDs): {best or 'none yet'}"])

    def check(self, path, data):
        row = dict(time=time.time(), path=path, sha256=hashlib.sha256(data).hexdigest())
        try:
            row |= verify(data, self.truth, dimensions=(self.case["inputs"], self.case["outputs"]))
        except ValueError as error:
            row |= dict(equivalent=False, error=str(error))
        if row["equivalent"]:
            (self.out / "circuits" / f"{row['sha256']}.aig").write_bytes(data)
            self.points.append((row["depth"], row["ands"]))
        with open(self.out / "submissions.jsonl", "a") as file:
            file.write(json.dumps(row) + "\n")
        if "error" in row:
            return f"not accepted: {row['error']}"
        if not row["equivalent"]:
            return f"wrong output for x = {row['counterexample']}"
        late = "" if row["depth"] <= self.case["depth"] else f", but deeper than {self.case['depth']}, so it does not count"
        return f"correct, {row['ands']} ANDs, depth {row['depth']}{late}"


def main():
    env = os.environ
    out = Path(env["FREEHAND_OUT"])
    (out / "circuits").mkdir(exist_ok=True)
    serve(Tools(Client(env["AGENTQ_SOCKET"], patience=60), env["AGENTQ_TASK"], json.loads(env["AGENTQ_TOOLS"]),
                float(env["AGENTQ_HOLD"]), out, json.loads(env["FREEHAND_CASE"]), int(env["FREEHAND_CHUNK"]),
                int(env["FREEHAND_SECONDS"])))


if __name__ == "__main__":
    main()

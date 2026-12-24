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
# Packs {path: bytes} and prints the length and the first slice of the text. MORE prints the rest from a file.
READ = """
import base64, glob, json, os, sys, zlib
rest, size, most, room, *names = sys.argv[1:]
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
if len(text) > int(size):
    with open(rest, "w") as file:
        file.write(text[int(size):])
print(len(text), text[:int(size)])
"""
MORE = """
import os, sys
rest, at, size = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
with open(rest) as file:
    file.seek(at)
    print(file.read(size))
if at + size >= os.path.getsize(rest):
    os.remove(rest)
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
        rest, text, size = f"/tmp/submission-{uuid.uuid4().hex}", "", None
        while size is None or len(text) < size:
            program = [READ, rest, str(self.chunk), str(FILES), str(BYTES), *paths] if size is None else \
                [MORE, rest, str(len(text) - self.chunk), str(self.chunk)]
            out = self.client.run(self.task, uuid.uuid4().hex, ["python3", "-c", *program])
            words = (out["output"] or "").split()  # Warnings, if any, come first.
            if out["state"] != "done" or out["exit"] or len(words) < (2 if size is None else 1):
                return "could not read the files: " + ((out["output"] or "").strip().split("\n")[-1] or str(out["reason"]))
            if size is None:
                size = int(words[-2])
            text += words[-1]
        try:
            found = json.loads(zlib.decompress(base64.b64decode(text)))
        except (ValueError, zlib.error):
            return "the files did not arrive whole; submit again"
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

"""The CPU search engine of the AIG repository (aig-search) as a stage of the relay schedule.

A batch configuration selects it with an `engine` section and a "cpu" stage in the schedule:

- repository, commit: where the source comes from. The batch builds exactly this commit.
- flags: compiler flags, on the batch host inside the pinned image.
- options: `epoch_ms`, the estimated work of a thread between exchanges.
- search: every search setting by name; `aig-search --settings` lists them.
"""

import math
from pathlib import Path
import re
import subprocess

from harness.baseline_guest import size

BINARY = "/aig_search"
# A pinned commit from before the passes moved to src/cpu has no such folder.
SOURCES = "src/aig", "src/cpu", "src/refactor", "src/rwr", "src/search"
INCLUDES = tuple(f"{path}/include" for path in SOURCES)


def number(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def check(engine):
    """Validate the `engine` section."""
    if not isinstance(engine, dict) or not all(isinstance(engine.get(k), dict) for k in ("options", "search")):
        raise ValueError("engine, options and search must be objects")
    if engine.keys() != {"repository", "commit", "flags", "options", "search"}:
        raise ValueError("unexpected or missing engine settings")
    if not isinstance(engine["repository"], str) or not re.fullmatch(r"[0-9a-f]{40}", engine["commit"]):
        raise ValueError("the engine needs a repository and a full commit")
    if not isinstance(engine["flags"], list) or not all(type(x) is str for x in engine["flags"]):
        raise ValueError("flags must be compiler flags")
    if engine["options"].keys() != {"epoch_ms"} or not number(engine["options"]["epoch_ms"]) or not engine["options"]["epoch_ms"]:
        raise ValueError("the engine needs a positive epoch_ms")
    if not engine["search"] or not all(re.fullmatch(r"[a-z_]+", k) and number(v) for k, v in engine["search"].items()):
        raise ValueError("invalid engine search settings")


def fetch(engine, folder):
    """Put the source of the pinned commit below folder and return its C++ files, relative to it."""
    git = ["git", "-C", str(folder)]
    folder.mkdir()
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "fetch", "-q", "--depth=1", engine["repository"], engine["commit"]], check=True)
    present = subprocess.check_output([*git, "ls-tree", "--name-only", engine["commit"], "--", *SOURCES],
                                      text=True).split()
    subprocess.run([*git, "checkout", "-q", engine["commit"], "--", *present], check=True)
    return sorted(str(p.relative_to(folder)) for s in present for p in (folder / s).glob("*.cpp"))


def command(engine, sources, folder, binary):
    """Compiler command for the fetched source."""
    return ["g++", *engine["flags"], *(f"-I{folder}/{path}" for path in INCLUDES),
            *(f"{folder}/{path}" for path in sources), "-o", str(binary)]


def search(binary, out, engine, jobs, seed, depth, starts, seconds, wall):
    """Run the engine for a CPU budget and return [(graph, ands, depth)] and its log."""
    arguments = ["--out", out, "--cpu", seconds, "--wall", wall, "--threads", jobs, "--seed", seed,
                 "--max-depth", depth, "--epoch-ms", engine["options"]["epoch_ms"]]
    for name, value in engine["search"].items():
        arguments += ["--set", f"{name}={value}"]
    done = subprocess.run([str(x) for x in (binary, *arguments, *starts)], check=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    front = []
    for line in done.stdout.splitlines():
        level, area, name = line.split()
        path = Path(out) / name
        if size(path) != (int(area), int(level)):
            raise ValueError(f"engine misreported {name}")
        front.append((path.read_bytes(), int(area), int(level)))
    return front, done.stderr.splitlines()

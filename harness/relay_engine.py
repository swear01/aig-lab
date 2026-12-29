"""The CPU search engine of the AIG repository (aig run search) as a stage of the relay schedule.

A batch configuration selects it with an `engine` section and a "cpu" stage in the schedule:

- repository, commit: where the source comes from. The batch builds exactly this commit.
- flags: compiler flags, on the batch host inside the pinned image.
- options: `epoch_ms`, the estimated work of a thread between exchanges, and its address/memory budget in MiB.
- search: every search setting by name; `aig run search --settings` lists them.
"""

import json
import math
from pathlib import Path
import re
import shlex
import subprocess

from harness.baseline_guest import size

BINARY = "/relay-aig"
SOURCES = ("CMakeLists.txt", "cmake", "src/aig", "src/analysis", "src/cpu", "src/eval", "src/flow",
           "src/refactor", "src/resub", "src/run", "src/rwr", "src/search")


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
    options = engine["options"]
    if options.keys() != {"epoch_ms", "memory_mib"} or type(options["memory_mib"]) is not int or options["memory_mib"] <= 0:
        raise ValueError("the engine needs epoch_ms and a positive memory_mib")
    if not number(options["epoch_ms"]) or not options["epoch_ms"]:
        raise ValueError("the engine needs a positive epoch_ms")
    if not engine["search"] or not all(re.fullmatch(r"[a-z_]+", k) and number(v) for k, v in engine["search"].items()):
        raise ValueError("invalid engine search settings")


def fetch(engine, folder):
    """Fetch the pinned offline build inputs, including the SDK header generator."""
    git = ["git", "-C", str(folder)]
    folder.mkdir()
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "fetch", "-q", "--depth=1", engine["repository"], engine["commit"]], check=True)
    present = subprocess.check_output([*git, "ls-tree", "--name-only", engine["commit"], "--", *SOURCES],
                                      text=True).split()
    subprocess.run([*git, "checkout", "-q", engine["commit"], "--", *present], check=True)


def commands(engine, folder, cpus):
    """Let the pinned project build its own flow ABI and CPU-only executable."""
    build = f"{folder}/aig_build"
    return [
        ["cmake", "-S", f"{folder}/aig_source", "-B", build, "-G", "Ninja",
         "-DAIG_CPU_ONLY=ON", "-DBUILD_TESTING=OFF", "-DAIG_ALLOW_OTHER_COMPILER=ON",
         "-DCMAKE_CXX_COMPILER=g++", "-DAIG_SEARCH_NATIVE=OFF",
         f"-DCMAKE_CXX_FLAGS={shlex.join(engine['flags'])}"],
        ["cmake", "--build", build, "--target", "aig", "--parallel", str(cpus)],
    ]


def search(binary, out, engine, jobs, seed, depth, starts, seconds, wall):
    """Use the trusted built-in flow in the read-only, offline solver container."""
    arguments = ["run", "search", "--out", out, "--cpu-seconds", seconds, "--seconds", wall,
                 "--threads", jobs, "--seed", seed, "--max-depth", depth,
                 "--epoch-ms", engine["options"]["epoch_ms"], "--memory-mib", engine["options"]["memory_mib"],
                 "--cpu", "--no-sandbox"]
    for name, value in engine["search"].items():
        arguments += ["--set", f"{name}={value}"]
    done = subprocess.run([str(x) for x in (binary, *arguments, *starts)], check=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    summary = json.loads((Path(out) / "summary.json").read_bytes())
    if summary["status"] != "ok" or not summary["results"]:
        raise ValueError("engine failed or returned no verified front")
    front = []
    for item in summary["results"]:
        name, area, level = item["file"], item["ands"], item["depth"]
        if item["verified"] is not True or name != f"d{level}.aig" or type(level) is not int or type(area) is not int:
            raise ValueError(f"invalid engine result {name}")
        path = Path(out) / name
        if path.is_symlink() or size(path) != (area, level):
            raise ValueError(f"engine misreported {name}")
        front.append((path.read_bytes(), area, level))
    return front, [*done.stderr.splitlines(), json.dumps(summary, separators=(",", ":"))]

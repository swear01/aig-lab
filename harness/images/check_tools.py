"""Offline integration fixture for bench.run with a two-input AND specification."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import aigtools
import lab_aig
from aigdriver import Session


def command(*args):
    result = subprocess.run(args, capture_output=True)
    if result.returncode:
        sys.stderr.buffer.write(result.stdout[-3000:] + result.stderr[-3000:])
        result.check_returncode()
    print("OK", *args, file=sys.stderr, flush=True)


def gpu_commands(prefix):
    """List the aig commands and flows with help, then run each one on the graph."""
    listing = subprocess.run(["aig", "-f", "/dev/stdin"], input=b"help\n", capture_output=True, check=True)
    names = [line.split()[0] for line in listing.stdout.decode().splitlines() if line.startswith("  ")]
    if "rewrite_pair" in names or "kick3" not in names or "fraig" not in names:
        raise RuntimeError("unexpected aig help listing")
    special = {"read": f"read /work/{prefix}.aig", "write": f"write /work/{prefix}-cmd.aig",
               "checkpoint": "checkpoint c", "restore": "restore c", "discard": "discard c"}
    order = ["read", "checkpoint", "restore", "discard"]
    lines = [special.get(name, name) for name in order + [n for n in names if n not in order]]
    lines += [f"help {name}" for name in names]
    script = Path(f"{prefix}-commands.txt")
    script.write_text("\n".join(lines) + "\n")
    command("aig", "-f", str(script))
    unknown = subprocess.run(["aig", "-f", "/dev/stdin"], input=b"rewrite_pair\n", capture_output=True)
    if unknown.returncode == 0 or b"unknown command 'rewrite_pair'" not in unknown.stdout:
        raise RuntimeError("rewrite_pair should be an unknown command")


def check(prefix):
    command("yosys", "-q", "-p", "read_verilog test.v; synth -top top; aigmap; write_aiger test.aig")
    command("abc", "-c", f"read_aiger test.aig; strash; balance; write_aiger {prefix}.aig")
    command("abc", "-c", f"read_aiger {prefix}.aig; resyn2; compress2rs; print_stats")
    with Session("aig", f"/work/{prefix}.aig", lock_path=None) as engine:
        engine.run("balance")
        engine.write(f"/work/{prefix}-gpu.aig")
    print("GPU round trip", prefix, file=sys.stderr, flush=True)
    gpu_commands(prefix)


Path("test.v").write_text("module top(input a, input b, output y); assign y = a & b; endmodule")
command("sha256sum", "-c", "/opt/eda/SHA256SUMS")
command("cadical", "--version")
graph = lab_aig.Graph()
graph.output(graph.and_(graph.input(), graph.input()))
assert graph.ands == 1 and graph.aiger().startswith(b"aig ")
check("base")
graph = aigtools.Aig.read("base.aig")
if graph.check() != dict(equivalent=True, ands=1, depth=1, counterexample=None):
    raise RuntimeError("aigtools disagrees on the AND fixture")
graph.outputs[0] ^= 1
wrong = graph.check()
if wrong["equivalent"] or wrong["counterexample"] is None:
    raise RuntimeError("aigtools missed an inverted output")
for name in ("aigtools.aag", "aigtools.aig"):
    graph.outputs[0] ^= 1
    graph.write(name)
    graph.outputs[0] ^= 1
    if aigtools.Aig.read(name).check()["equivalent"] is not True:
        raise RuntimeError(f"aigtools round trip failed for {name}")
command("python3", "-m", "aigtools", "base.aig")
start = subprocess.run(["python3", "-m", "taskaig", "/work/start.aig"], capture_output=True, check=True)
if json.loads(start.stdout)["ands"] != 1:
    raise RuntimeError("taskaig built an unexpected graph for the AND fixture")
equivalence = subprocess.run(["abc", "-c", "cec /work/base.aig /work/start.aig"], capture_output=True, text=True)
if "Networks are equivalent" not in equivalence.stdout:
    raise RuntimeError("taskaig graph differs from the Yosys graph")
if aigtools.Aig.read("/work/start.aig").check() != dict(equivalent=True, ands=1, depth=1, counterexample=None):
    raise RuntimeError("aigtools rejects the taskaig graph")
command("cp", "-r", "/opt/src", "/work/src")
jobs = str(len(os.sched_getaffinity(0)))
os.environ["PATH"] = "/work/install/bin:" + os.environ["PATH"]
for tool, path in (("abc", "abc/src/base/main/main.c"), ("yosys", "yosys/kernel/driver.cc"),
                   ("aig", "aig/src/main.cpp")):
    with (Path("src") / path).open("a") as source:
        source.write('\nconst char *lab_rebuild_marker = "local-tool-rebuilt";\n')
    command("rebuild", tool, "/work/src", "/work/install", jobs)
    binary = Path(shutil.which(tool))
    if binary.parent != Path("/work/install/bin") or b"local-tool-rebuilt" not in binary.read_bytes():
        raise RuntimeError(f"missing local modification for {tool}")
os.environ["ABC"] = "/work/install/bin/abc"
check("local")
command("sha256sum", "-c", "/opt/eda/SHA256SUMS")
sys.stdout.buffer.write(Path("local-gpu.aig").read_bytes())

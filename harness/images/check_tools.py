"""Offline integration fixture for bench.run with a two-input AND specification."""

import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import textwrap
import time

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
    direct = subprocess.run(["aig", "help"], capture_output=True, check=True)
    if direct.stdout != listing.stdout:
        raise RuntimeError("aig help should print the same listing as help in a script")
    for name in ("kick3", "rewrite"):
        script_help = subprocess.run(["aig", "-f", "/dev/stdin"], input=f"help {name}\n".encode(),
                                     capture_output=True, check=True)
        if subprocess.run(["aig", "help", name], capture_output=True, check=True).stdout != script_help.stdout:
            raise RuntimeError(f"aig help {name} should match help {name} in a script")
    bad = subprocess.run(["aig", "help", "rewrite_pair"], capture_output=True)
    if bad.returncode == 0 or b"unknown command 'rewrite_pair'" not in bad.stdout + bad.stderr:
        raise RuntimeError("aig help rewrite_pair should fail as an unknown command")
    if b"aig help" not in subprocess.run(["aig", "--help"], capture_output=True, check=True).stdout:
        raise RuntimeError("aig --help should point to aig help")
    print("OK aig help [NAME]", file=sys.stderr, flush=True)
    unknown = subprocess.run(["aig", "-f", "/dev/stdin"], input=b"rewrite_pair\n", capture_output=True)
    if unknown.returncode == 0 or b"unknown command 'rewrite_pair'" not in unknown.stdout:
        raise RuntimeError("rewrite_pair should be an unknown command")


def check(prefix):
    command("yosys", "-q", "-p", "read_verilog test.v; synth -top top; aigmap; write_aiger test.aig")
    command("abc", "-c", f"read_aiger test.aig; strash; balance; write_aiger {prefix}.aig")
    command("abc", "-c", f"read_aiger {prefix}.aig; resyn2; compress2rs; print_stats")
    skipped = subprocess.run(["abc", "-s", "-c", f"read_aiger {prefix}.aig; resyn2"],
                             capture_output=True, text=True)
    if "unknown command 'resyn2'" not in skipped.stdout + skipped.stderr:
        raise RuntimeError("abc -s should skip the startup aliases, as README.txt says")
    with Session("aig", f"/work/{prefix}.aig", lock_path=None) as engine:
        engine.run("balance")
        engine.write(f"/work/{prefix}-gpu.aig")
    print("GPU round trip", prefix, file=sys.stderr, flush=True)
    gpu_commands(prefix)


ABC_ERRORS = ("Error", "failed", "no mapping", "not available", "only possible",
              "only for", "There is no", "annot", "Empty network")


def recipe_blocks(text):
    return {name: textwrap.dedent(body) for name, body in
            re.findall(r"^[ \t]*# begin-recipe (\w+)\n(.*?)^[ \t]*# end-recipe \1$", text, re.M | re.S)}


def equivalent(first, second):
    result = subprocess.run(["abc", "-c", f"cec {first} {second}"], capture_output=True, text=True)
    if "are equivalent" not in result.stdout:
        sys.stderr.write(result.stdout[-2000:] + result.stderr[-2000:])
        raise RuntimeError(f"{second} is not equivalent to {first}")


def check_recipes():
    text = Path("/opt/eda/README.txt").read_text()
    Path("adder.v").write_text("module top(input [7:0] a, input [7:0] b, output [8:0] y);"
                               " assign y = a + b; endmodule")
    command("yosys", "-q", "-p", "read_verilog adder.v; synth -top top; aigmap; write_aiger in.aig")
    abc_lines = re.findall(r'^    (abc -c "[^"\n]*")$', text, re.M)
    if len(abc_lines) < 6:
        raise RuntimeError("README ABC recipes not found")
    for line in abc_lines:
        Path("out.aig").unlink(missing_ok=True)
        result = subprocess.run(shlex.split(line), capture_output=True, text=True)
        output = result.stdout + result.stderr
        if result.returncode or any(word in output for word in ABC_ERRORS) or not Path("out.aig").exists():
            sys.stderr.write(output[-3000:])
            raise RuntimeError(f"README recipe failed: {line}")
        equivalent("in.aig", "out.aig")
        print("RECIPE", line, file=sys.stderr, flush=True)
    blocks = recipe_blocks(text)
    if set(blocks) != {"start", "check"}:
        raise RuntimeError("README background recipes not found")
    Path("start.py").write_text(blocks["start"])
    Path("check.py").write_text(blocks["check"])
    command("python3", "start.py")
    deadline = time.monotonic() + 120
    while True:
        out = subprocess.run(["python3", "check.py"], capture_output=True, text=True, check=True).stdout
        if out.count("done") == 2:
            break
        if time.monotonic() > deadline:
            raise RuntimeError("background recipe did not finish\n" + out)
        time.sleep(1)
    for seed in (1, 2):
        log = Path(f"search{seed}.log").read_text()
        if any(word in log for word in ABC_ERRORS) or "and =" not in log:
            raise RuntimeError("background recipe log:\n" + log[-2000:])
        equivalent("in.aig", f"best{seed}.aig")
    print("RECIPES OK", file=sys.stderr, flush=True)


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
aigtools.Aig.read("base.aig").write("ascii.aag")
ascii_read = subprocess.run(["abc", "-c", "read_aiger ascii.aag; print_stats"], capture_output=True, text=True)
if ascii_read.returncode or "Wrong input file format" not in ascii_read.stdout:
    raise RuntimeError("README.txt says ABC rejects ASCII AIGER with exit status 0")
command("python3", "-m", "aigtools", "--convert", "ascii.aag", "converted.aig")
converted = subprocess.run(["abc", "-c", "read_aiger converted.aig; print_stats"], capture_output=True, text=True)
if not re.search(r"and =\s+1\s+lev =\s+1", converted.stdout):
    raise RuntimeError("ABC cannot read the converted graph")
start = subprocess.run(["python3", "-m", "taskaig", "/work/start.aig"], capture_output=True, check=True)
if json.loads(start.stdout)["ands"] != 1:
    raise RuntimeError("taskaig built an unexpected graph for the AND fixture")
equivalence = subprocess.run(["abc", "-c", "cec /work/base.aig /work/start.aig"], capture_output=True, text=True)
if "Networks are equivalent" not in equivalence.stdout:
    raise RuntimeError("taskaig graph differs from the Yosys graph")
if aigtools.Aig.read("/work/start.aig").check() != dict(equivalent=True, ands=1, depth=1, counterexample=None):
    raise RuntimeError("aigtools rejects the taskaig graph")
check_recipes()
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

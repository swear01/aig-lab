"""Offline integration fixture for bench.run with a two-input AND specification."""

import os
from pathlib import Path
import shutil
import subprocess
import sys

import lab_aig
from aigdriver import Session


def command(*args):
    result = subprocess.run(args, capture_output=True)
    if result.returncode:
        sys.stderr.buffer.write(result.stdout[-3000:] + result.stderr[-3000:])
        result.check_returncode()
    print("OK", *args, file=sys.stderr, flush=True)


def check(prefix):
    command("yosys", "-q", "-p", "read_verilog test.v; synth -top top; aigmap; write_aiger test.aig")
    command("abc", "-c", f"read_aiger test.aig; strash; balance; write_aiger {prefix}.aig")
    command("abc", "-c", f"read_aiger {prefix}.aig; resyn2; compress2rs; print_stats")
    with Session("aig", f"/work/{prefix}.aig", lock_path=None) as engine:
        engine.run("balance")
        engine.write(f"/work/{prefix}-gpu.aig")
    print("GPU round trip", prefix, file=sys.stderr, flush=True)


Path("test.v").write_text("module top(input a, input b, output y); assign y = a & b; endmodule")
command("sha256sum", "-c", "/opt/eda/SHA256SUMS")
command("cadical", "--version")
graph = lab_aig.Graph()
graph.output(graph.and_(graph.input(), graph.input()))
assert graph.ands == 1 and graph.aiger().startswith(b"aig ")
check("base")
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

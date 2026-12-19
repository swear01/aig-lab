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

import aigblocks
import aigtools
import aigwords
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
    if set(blocks) != {"start", "check", "depth", "tool", "starts", "depthfirst", "parts"}:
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
    check_depth_recipe(blocks["depth"])
    check_blocks(blocks)
    print("RECIPES OK", file=sys.stderr, flush=True)


def check_depth_recipe(flow):
    """Bring a 48-level ripple-carry adder under the depth limit of 24 with the README flow."""
    Path("deep.v").write_text(
        "module top(input [23:0] a, input [23:0] b, output [24:0] y); wire [24:0] c;"
        " assign c[0] = 1'b0; genvar i; for (i = 0; i < 24; i = i + 1) begin : fa"
        " assign y[i] = a[i] ^ b[i] ^ c[i];"
        " assign c[i+1] = (a[i] & b[i]) | (c[i] & (a[i] ^ b[i])); end"
        " assign y[24] = c[24]; endmodule")
    command("yosys", "-q", "-p", "read_verilog deep.v; synth -top top; aigmap; write_aiger /work/deep.aig")
    if abc_stats("/work/deep.aig")[1] <= 24:
        raise RuntimeError("the depth recipe fixture is not over the limit")
    rejected = subprocess.run(["aig", "-f", "/dev/stdin"], capture_output=True, text=True,
                              input="read /work/deep.aig\nkick3 --max-depth 24\n")
    if rejected.returncode == 0 or "is below the current depth" not in rejected.stdout + rejected.stderr:
        raise RuntimeError("README.txt says --max-depth below the current depth fails")
    Path("depth.txt").write_text(flow)
    command("aig", "-f", "depth.txt")
    ands, depth = abc_stats("/work/fixed.aig")
    if depth > 24:
        raise RuntimeError(f"the depth recipe left depth {depth}")
    equivalent("/work/deep.aig", "/work/fixed.aig")
    print("DEPTH RECIPE", ands, depth, file=sys.stderr, flush=True)


def check_blocks(blocks):
    """Run the README composition examples and the blocks that need a real tool on the adder."""
    for name in ("starts", "depthfirst", "parts"):
        Path("best.aig").unlink(missing_ok=True)
        Path(f"{name}.py").write_text(blocks[name])
        command("python3", f"{name}.py")
        equivalent("in.aig", "best.aig")
    depth = str(abc_stats("in.aig")[1])
    cli = ("python3", "-m", "aigblocks")
    for name in aigblocks.RECIPES:
        command(*cli, "recipe", name, "in.aig", "block.aig")
        equivalent("in.aig", "block.aig")
    steps = [f"gpu:{flow}" for flow in aigblocks.GPU_FLOWS] + ["gpu:rewrite -d --rounds 0", "deepsyn:1", "abc:&dc2"]
    for step in steps:
        command(*cli, "apply", "in.aig", "block.aig", step, "--max-depth", depth)
        equivalent("in.aig", "block.aig")
    for args in (("yosys", "in.aig"), ("yosys", "adder.v"), ("from-bdd", "in.aig"), ("from-davio", "in.aig"),
                 *(("collapse", "in.aig", "--form", form) for form in ("strash", "muxes", "sop")),
                 ("critical-depth", "in.aig", "--max-depth", str(int(depth) - 1), "--time", "20")):
        command(*cli, args[0], args[1], "block.aig", *args[2:])
        equivalent("in.aig", "block.aig")
    command(*cli, "from-task", "block.aig")
    command(*cli, "check", "block.aig")
    command(*cli, "list")
    print("AIGBLOCKS OK", file=sys.stderr, flush=True)


def check_tool_recipe():
    """Run the README tool-change example verbatim and time it."""
    blocks = recipe_blocks(Path("/opt/eda/README.txt").read_text())
    if "tool" not in blocks:
        raise RuntimeError("README tool recipe not found")
    started = time.monotonic()
    result = subprocess.run(["bash", "-euo", "pipefail", "-c", blocks["tool"]], capture_output=True, text=True,
                            env={**os.environ, "JOBS": str(len(os.sched_getaffinity(0)))})
    if result.returncode or "well-balanced AIG (local build)" not in result.stdout:
        sys.stderr.write(result.stdout[-2000:] + result.stderr[-2000:])
        raise RuntimeError("README tool recipe failed")
    print(f"TOOL RECIPE {time.monotonic() - started:.1f}s", file=sys.stderr, flush=True)
    shutil.rmtree("/work/src")
    shutil.rmtree("/work/install")


def check_search():
    """Run aigsearch on the ripple adder under a depth limit and let cec judge the result."""
    ands, depth = abc_stats("in.aig")
    for seed in range(1, 5):
        result = subprocess.run(["python3", "-m", "aigsearch", "in.aig", "found.aig", "--max-depth", str(depth),
                                 "--time", "6", "--jobs", "2", "--seed", str(seed), "--aig"],
                                capture_output=True, text=True)
        if result.returncode:
            sys.stderr.write(result.stdout[-2000:] + result.stderr[-2000:])
            raise RuntimeError("aigsearch found nothing within the depth of its input")
        found = json.loads(result.stdout.splitlines()[-1])
        if found["ands"] > ands or found["depth"] > depth or abc_stats("found.aig") != (found["ands"], found["depth"]):
            raise RuntimeError(f"aigsearch result is inconsistent: {found}")
        if not found["runs"] or found["aig_failures"]:
            raise RuntimeError(f"aigsearch ran no flows or the aig flows failed: {found}")
        equivalent("in.aig", "found.aig")
        if found["aig_runs"]:
            break
    else:
        raise RuntimeError("aigsearch never ran an aig flow in four seeds")
    print("AIGSEARCH", ands, "->", found["ands"], file=sys.stderr, flush=True)


def check_words():
    """Simulate every word-level generator on all inputs of small widths, then pass one through ABC."""
    def signed(v):
        return v - 16 if v > 7 else v

    def verify(widths, build, expected):
        builder = aigwords.Builder(*widths)
        builder.output(*build(builder))
        graph = builder.aig()
        rows = graph.simulate(0, 1 << sum(widths))
        for x in range(1 << sum(widths)):
            values, rest = [], x
            for width in widths:
                rest, value = divmod(rest, 1 << width)
                values.append(value)
            word = shift = 0
            for value, width in expected(*values):
                word |= (value % (1 << width)) << shift
                shift += width
            if shift != len(rows) or sum((row >> x & 1) << i for i, row in enumerate(rows)) != word:
                raise RuntimeError(f"aigwords is wrong on widths {widths}, inputs {values}")

    for arch in aigwords.ADDERS:
        verify((4, 4), lambda b: [*b.add(*b.words, arch=arch), *b.sub(*b.words, arch=arch),
                                  b.abs_(b.words[0], arch), b.absdiff(*b.words, True, arch)],
               lambda x, y: [(x + y, 4), (x + y >> 4, 1), (x - y, 4), (x < y, 1),
                             (abs(signed(x)), 4), (abs(signed(x) - signed(y)), 4)])
    for arch in aigwords.COMPARATORS:
        verify((4, 4), lambda b: [b.equal(*b.words), b.less(*b.words, False, arch),
                                  b.min_(*b.words, True, arch), b.max_(*b.words, False, arch)],
               lambda x, y: [(x == y, 1), (x < y, 1), (min(signed(x), signed(y)), 4), (max(x, y), 4)])
    for arch in aigwords.MULTIPLIERS:
        verify((4, 4), lambda b: [b.mul(*b.words, False, arch, "kogge_stone"), b.mul(*b.words, True, arch)],
               lambda x, y: [(x * y, 8), (signed(x) * signed(y), 8)])
    for arch in aigwords.COUNTERS:
        verify((9,), lambda b: [b.popcount(b.words[0], arch)], lambda x: [(bin(x).count("1"), 4)])
    verify((5, 3), lambda b: [b.shift(*b.words), b.shift(*b.words, True, "sign"), b.shift(*b.words, False, "rotate")],
           lambda x, s: [(x << s, 5), ((x - 32 if x > 15 else x) >> s, 5), (x << s % 5 | x >> (5 - s % 5), 5)])
    verify((6,), lambda b: [*b.priority(b.words[0]), *b.priority(b.words[0], lowest=True)],
           lambda x: [(max(x.bit_length() - 1, 0), 3), (x > 0, 1), (max((x & -x).bit_length() - 1, 0), 3), (x > 0, 1)])
    verify((2, 3, 3, 3), lambda b: [b.decode(b.words[0]), b.choose(b.words[0], b.words[1:])],
           lambda s, *c: [(1 << s, 4), (c[s] if s < 3 else 0, 3)])

    for arch in ("array", "dadda"):
        command("python3", "-m", "aigwords", "mul", f"mul-{arch}.aig", "--widths", "6,6", "--arch", arch)
    equivalent("mul-array.aig", "mul-dadda.aig")
    Path("mul.v").write_text("module top(input [5:0] a, input [5:0] b, output [11:0] y);"
                             " assign y = a * b; endmodule")
    command("yosys", "-q", "-p", "read_verilog mul.v; synth -top top; aigmap; write_aiger mul-yosys.aig")
    equivalent("mul-yosys.aig", "mul-dadda.aig")
    print("AIGWORDS", *abc_stats("mul-dadda.aig"), file=sys.stderr, flush=True)


def abc_stats(path):
    """Return the ANDs and levels ABC reports; the fixture has too many inputs for aigtools."""
    out = subprocess.run(["abc", "-c", f"read_aiger {path}; print_stats"], capture_output=True, text=True).stdout
    found = re.search(r"and =\s*(\d+)\s+lev =\s*(\d+)", out)
    if not found:
        raise RuntimeError("ABC could not measure " + path + "\n" + out[-1000:])
    return int(found[1]), int(found[2])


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
deeper = aigtools.Aig([1, 2], [8], {3: (2, 4), 4: (6, 4)})
over = deeper.check()
if not over["equivalent"] or over.get("depth_limit") != 1 or "kick3 --max-depth 1" not in over["hint"]:
    raise RuntimeError("aigtools should hint at the depth recipe over the limit")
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
check_tool_recipe()
check_search()
check_words()
command("cp", "-a", "/opt/src", "/work/src")
jobs = str(len(os.sched_getaffinity(0)))
os.environ["PATH"] = "/work/install/bin:" + os.environ["PATH"]
for tool, path in (("abc", "abc/src/base/main/main.c"), ("yosys", "yosys/kernel/driver.cc"),
                   ("aig", "aig/src/main.cpp")):
    with (Path("src") / path).open("a") as source:
        source.write('\nconst char *lab_rebuild_marker = "local-tool-rebuilt";\n')
    started = time.monotonic()
    command("rebuild", tool, "/work/src", "/work/install", jobs)
    print(f"REBUILD {tool} {time.monotonic() - started:.1f}s", file=sys.stderr, flush=True)
    binary = Path(shutil.which(tool))
    if binary.parent != Path("/work/install/bin") or b"local-tool-rebuilt" not in binary.read_bytes():
        raise RuntimeError(f"missing local modification for {tool}")
os.environ["ABC"] = "/work/install/bin/abc"
check("local")
command("sha256sum", "-c", "/opt/eda/SHA256SUMS")
sys.stdout.buffer.write(Path("local-gpu.aig").read_bytes())

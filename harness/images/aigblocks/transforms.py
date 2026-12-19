"""Single-step transforms. Edit RECIPES to add your own flows."""

import json
from pathlib import Path
import re

from .core import Aig, ToolError, load, result, run, workdir

RECIPES = {
    # area
    "compress": "resyn2; compress2rs; compress2rs",
    "compress2rs": "compress2rs; compress2rs",
    "resyn2rs-dc2": "resyn2rs; dc2",
    "dc2": "dc2; dc2",
    "rewrite-z": "refactor -z; rewrite -z; resub -K 8 -N 2; rewrite -z; balance",
    "remap-k6": "&get; &dch -f; &if -a -K 6; &mfs -e; &st; &put; compress2rs",
    "remap-k4": "&get; &dch -f; &if -a -K 4; &mfs -e; &st; &put; compress2rs; balance",
    "mfs-k4": "dch -f; if -K 4 -a; mfs2; strash; compress2rs",
    "mfs-k6": "dc2; dch -f; if -K 6 -a; mfs2 -W 20; strash; dc2",
    # depth (these usually add ANDs: recover area afterwards)
    "sop-k6": "dch -f; if -g -K 6; strash; balance",
    "dsd": "&get; &sopb; &dsdb; &st; &b -d; &put",
    "dch-sop": "&get; &dch -f; &if -g -K 6; &st; &put",
    "lut4-depth": "dch -f; if -K 4 -a; strash; balance; compress2rs",
    "balance": "balance; rewrite -l; refactor -l; balance",
}
AREA = ("compress", "compress2rs", "resyn2rs-dc2", "dc2", "rewrite-z", "remap-k6", "remap-k4", "mfs-k4", "mfs-k6")
DEPTH = ("sop-k6", "dsd", "dch-sop", "lut4-depth", "balance")
GPU_FLOWS = ("kick3", "polish", "qualrs", "depthrs", "cleanrs")
_BOUNDED = set(GPU_FLOWS) | {"rewrite", "refactor", "dcrefactor", "resub", "resyn2rs", "balance", "b", "cover",
                             "fraig", "rewire"}


def abc(graph, commands, timeout=None):
    """Run any ABC commands on a graph. Commands that are all &-commands are wrapped in &get/&put."""
    parts = [part.strip() for part in commands.split(";") if part.strip()]
    heads = [part.split()[0] for part in parts]
    if any(head.startswith("&") for head in heads) and "&put" not in heads:
        if not all(head.startswith("&") for head in heads):
            raise ValueError("&-commands change a separate graph: bring it back with &put")
        parts = ([] if "&get" in heads else ["&get"]) + parts + ["&put"]
    with workdir() as work:
        load(graph).write(work / "in.aig")
        script = "; ".join(["read_aiger in.aig", "strash", *parts, "strash", "write_aiger out.aig"])
        output = run(["abc", "-c", script], timeout, work)
        return result(work / "out.aig", output, "abc")


def recipe(graph, name, timeout=None):
    """Run a named flow from RECIPES."""
    if name not in RECIPES:
        raise ValueError(f"unknown recipe {name!r}; recipes: {', '.join(RECIPES)}")
    return abc(graph, RECIPES[name], timeout)


def deepsyn(graph, seconds, seed=0, timeout=None):
    """Run &deepsyn for whole seconds. ABC accepts seeds 0..100, so seed is taken modulo 101."""
    return abc(graph, f"&deepsyn -T {max(1, int(seconds))} -S {seed % 101}", timeout)


def gpu(graph, commands="kick3", max_depth=None, timeout=None):
    """Run aig commands or flows, separated by ';' or newlines.

    max_depth bounds every optimizer. aig rejects a bound below the current depth, so
    a deeper graph is held to its own depth instead: use depth_fix to get under L.
    """
    lines = [line.strip() for line in re.split(r"[;\n]", commands) if line.strip()]
    graph = load(graph)
    if max_depth is not None:
        max_depth = max(max_depth, graph.depth)
        lines = [f"{line} --max-depth {max_depth}" if line.split()[0] in _BOUNDED and "--max-depth" not in line
                 else line for line in lines]
    with workdir() as work:
        graph.write(work / "in.aig")
        (work / "flow.txt").write_text("\n".join(["read in.aig", *lines, "write out.aig"]) + "\n")
        output = run(["aig", "-f", "flow.txt"], timeout, work)
        return result(work / "out.aig", output, "aig")


def yosys(source, passes="synth -flatten -top {top}", top="top", timeout=None):
    """Synthesize a Verilog file (or rework a graph) with Yosys passes and return the AIG.

    A Verilog file's inputs and outputs follow the port declarations, low bit first;
    a graph keeps its own order.
    """
    with workdir() as work:
        verilog = not isinstance(source, Aig) and Path(source).suffix in (".v", ".sv")
        if verilog:
            (work / "in.v").write_bytes(Path(source).read_bytes())
            read = "read_verilog -sv in.v"
        else:
            load(source).write(work / "in.aig")
            read = f"read_aiger -module_name {top} in.aig"
        script = f"{read}; {passes.format(top=top)}; aigmap; write_aiger -map map.txt out.aig; write_json ports.json"
        output = run(["yosys", "-q", "-p", script], timeout, work)
        graph = result(work / "out.aig", output, "yosys")
        return _declared(graph, work, top) if verilog else graph


def _declared(graph, work, top):
    """Reorder inputs and outputs, which write_aiger sorts by name id, to port declaration order."""
    ports = {name: i for i, name in enumerate(json.loads((work / "ports.json").read_text())["modules"][top]["ports"])}
    found = {"input": [], "output": []}
    for line in (work / "map.txt").read_text().splitlines():
        kind, index, bit, name = line.split(maxsplit=3)
        if kind in found:
            found[kind].append((ports[name], int(bit), int(index)))
    inputs, outputs = ([index for *_, index in sorted(found[kind])] for kind in ("input", "output"))
    if (len(inputs), len(outputs)) != (len(graph.inputs), len(graph.outputs)):
        raise ToolError("yosys: the port map does not match the graph")
    return Aig([graph.inputs[i] for i in inputs], [graph.outputs[i] for i in outputs], graph.gates)


def collapse(graph, form="muxes", timeout=None):
    """Collapse to BDDs and rebuild: form is 'strash', 'muxes' or 'sop'. Small functions only."""
    flows = {"strash": "collapse; strash", "muxes": "collapse; muxes; strash; dc2",
             "sop": "collapse; sop; fx; strash"}
    if form not in flows:
        raise ValueError(f"form must be one of {', '.join(flows)}")
    return abc(graph, flows[form], timeout)


def apply(graph, step, max_depth=None, timeout=None, seed=0):
    """Apply one step: a recipe name, "abc:CMDS", "gpu:CMDS", "deepsyn:SECONDS" or a function g -> g.

    max_depth bounds the gpu steps only; ABC has no depth bound, so check .depth afterwards.
    """
    if callable(step):
        return step(load(graph))
    kind, colon, body = step.partition(":")
    if not colon:
        return recipe(graph, step, timeout)
    if kind == "abc":
        return abc(graph, body, timeout)
    if kind == "gpu":
        return gpu(graph, body, max_depth, timeout)
    if kind == "deepsyn":
        seconds = int(body)
        if timeout is not None:
            seconds = min(seconds, max(1, int(timeout) - 1))  # leave ABC time to start and write
        return deepsyn(graph, seconds, seed, timeout)
    raise ValueError(f"unknown step {step!r}")

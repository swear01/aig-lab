"""Every block from a shell: python3 -m aigblocks BLOCK ..., one JSON line per result.

    python3 -m aigblocks list
    python3 -m aigblocks apply in.aig out.aig compress "gpu:kick3" --max-depth 24
    python3 -m aigblocks from-bdd task out.aig --search 30
    python3 -m aigblocks check out.aig
"""

import argparse
import json
from pathlib import Path
import random
import sys

import aigwords

from . import __doc__ as package_doc
from . import construct, local, measure, search, tradeoff, transforms
from .core import DepthError, ToolError, load


def show(value):
    print(json.dumps(value), flush=True)


def save(graph, path, **extra):
    graph.write(path)
    show(dict(path=str(path), ands=graph.ands, depth=graph.depth, **extra))


def numbers(text):
    return [int(part) for part in text.split(",")]


def parser():
    top = argparse.ArgumentParser(prog="aigblocks", description=__doc__,
                                  formatter_class=argparse.RawDescriptionHelpFormatter)
    blocks = top.add_subparsers(dest="block", required=True, metavar="BLOCK")

    def block(name, help, function, *positional):
        item = blocks.add_parser(name, help=help, description=help)
        for argument in positional:
            item.add_argument(argument)
        item.set_defaults(function=function)
        return item

    def option(item, *flags, **kwargs):
        item.add_argument(*flags, **kwargs)

    def depth(item, required=True):
        option(item, "--max-depth", type=int, required=required, help="depth limit L")

    def timeout(item):
        option(item, "--time", type=float, help="seconds before stopping")

    def seed(item):
        option(item, "--seed", type=int, default=0)

    def steps(item, default):
        option(item, "--step", action="append", help=f"step, repeatable (default: {', '.join(default)})")

    block("list", "list every block and recipe", lambda a: print(
        package_doc.strip() + "\n\nBlocks: " + ", ".join(sorted(blocks.choices)) + "\n\nRecipes:\n" +
        "\n".join(f"  {name:14}{flow}" for name, flow in transforms.RECIPES.items()) +
        "\nGPU flows: " + ", ".join(transforms.GPU_FLOWS)))

    item = block("apply", "apply steps in turn: recipe names, abc:CMDS, gpu:CMDS or deepsyn:SECONDS",
                 None, "source", "out")
    item.add_argument("steps", nargs="+")
    depth(item, False), timeout(item), seed(item)

    def run_apply(a):
        graph, budget = load(a.source), search.Budget(a.time)
        for step in a.steps:
            graph = transforms.apply(graph, step, a.max_depth, budget.left(), a.seed)
        save(graph, a.out)
    item.set_defaults(function=run_apply)

    item = block("abc", "run any ABC commands", lambda a: save(transforms.abc(a.source, a.cmd, a.time), a.out),
                 "source", "out")
    option(item, "--cmd", required=True), timeout(item)
    item = block("recipe", "run a named ABC flow", lambda a: save(transforms.recipe(a.source, a.name, a.time), a.out),
                 "name", "source", "out")
    timeout(item)
    item = block("deepsyn", "run &deepsyn with a seed",
                 lambda a: save(transforms.deepsyn(a.source, a.time, a.seed), a.out), "source", "out")
    option(item, "--time", type=int, required=True), seed(item)
    item = block("gpu", "run CUDA aig commands or flows",
                 lambda a: save(transforms.gpu(a.source, a.cmd, a.max_depth, a.time), a.out), "source", "out")
    option(item, "--cmd", default="kick3"), depth(item, False), timeout(item)
    item = block("yosys", "Verilog (or a graph) through Yosys passes",
                 lambda a: save(transforms.yosys(a.source, a.passes, a.top, a.time), a.out), "source", "out")
    option(item, "--passes", default="synth -flatten -top {top}"), option(item, "--top", default="top"), timeout(item)
    item = block("collapse", "collapse and rebuild",
                 lambda a: save(transforms.collapse(a.source, a.form, a.time), a.out), "source", "out")
    option(item, "--form", choices=("strash", "muxes", "sop"), default="muxes"), timeout(item)

    item = block("from-task", "truth-table graph of /task/function.py",
                 lambda a: save(construct.from_task(a.flow, a.task), a.out), "out")
    option(item, "--flow"), option(item, "--task", default="/task")

    for name, build, help in (("from-bdd", construct.from_bdd, "multiplexer (BDD) graph"),
                              ("from-davio", construct.from_davio, "XOR/AND (Reed-Muller) graph")):
        item = block(name, help + "; source is a graph file or 'task'", None, "source", "out")
        option(item, "--order", type=numbers, help="inputs from the root down, e.g. 3,2,1,0")
        option(item, "--search", type=float, help="seconds of input-order search"), seed(item), depth(item, False)

        def run_ordered(a, build=build):
            n, rows = construct.tables_of(a.source)
            if a.search:
                order, graph = construct.order_search(lambda o: build(n, rows, o), n, a.search, a.seed,
                                                      limit=a.max_depth)
                save(graph, a.out, order=order)
            else:
                save(build(n, rows, a.order), a.out)
        item.set_defaults(function=run_ordered)

    block("from-sop", "irredundant two-level cover; source is a graph file or 'task'",
          lambda a: save(construct.from_sop(*construct.tables_of(a.source)), a.out), "source", "out")
    item = block("from-shannon", "split on one input and join the cofactors with a multiplexer",
                 lambda a: save(construct.from_shannon(*construct.tables_of(a.source), a.var,
                                                       getattr(construct, "from_" + a.cofactor)), a.out),
                 "source", "out")
    option(item, "--var", type=int, required=True)
    option(item, "--cofactor", choices=("bdd", "davio", "sop"), default="bdd", help="how to build each half")
    item = block("from-symmetric", "count a symmetric input group, then select",
                 lambda a: save(construct.from_symmetric(*construct.tables_of(a.source), a.group), a.out),
                 "source", "out")
    option(item, "--group", type=numbers, help="inputs, default the largest symmetric group")

    item = block("gates", "build from a Python expression over b (Gates) and x (input literals)", None, "out")
    option(item, "--inputs", type=int, required=True)
    option(item, "--expr", required=True, help='for example "[b.mux(x[0], x[1], x[2])]"')

    def run_gates(a):
        builder = construct.Gates(a.inputs)
        builder.output(eval(a.expr, {"b": builder, "x": builder.words[0]}))
        save(builder.aig(), a.out)
    item.set_defaults(function=run_gates)
    block("words", "word-level components (same as python3 -m aigwords)", None)

    block("stats", "ANDs, depth, per-output depth and support",
          lambda a: show(measure.stats(a.source)), "source")
    item = block("check", "compare on every input with the task, or with --ref",
                 lambda a: show(measure.check(a.source, a.ref, a.task)), "source")
    option(item, "--ref", default="task"), option(item, "--task", default="/task")
    item = block("critical", "gates with no slack against a depth limit", None, "source")
    depth(item, False)

    def run_critical(a):
        found = measure.critical(a.source, a.max_depth)
        show(dict(limit=found["limit"], critical=found["critical"],
                  negative=sum(s < 0 for s in found["slack"].values())))
    item.set_defaults(function=run_critical)

    item = block("cone", "keep only some outputs", lambda a: save(local.cone(a.source, a.outputs), a.out),
                 "source", "out")
    option(item, "--outputs", type=numbers, required=True)
    item = block("replace", "take some outputs from another graph",
                 lambda a: save(local.replace_outputs(a.source, a.outputs, a.part), a.out), "source", "part", "out")
    option(item, "--outputs", type=numbers, required=True)
    item = block("merge", "best graph per output, shared logic",
                 lambda a: save(local.merge(a.sources), a.out), "out")
    item.add_argument("sources", nargs="+")
    item = block("window", "optimize cut windows with a step and stitch them back", None, "source", "out")
    option(item, "--step", default="collapse; sop; fx; strash", help="ABC commands joined by ;, or a recipe name, abc:, gpu: or deepsyn:")
    option(item, "--size", type=int, default=8), option(item, "--count", type=int, default=50)
    depth(item, False), timeout(item), seed(item)

    def run_window(a):
        plain = ":" not in a.step and a.step not in transforms.RECIPES
        step = "abc:" + a.step if plain else a.step
        budget = search.Budget(a.time)
        save(local.rewrite_windows(a.source, lambda part: transforms.apply(part, step, timeout=budget.left()), a.size, a.count,
                                   a.seed, a.max_depth, a.time), a.out)
    item.set_defaults(function=run_window)

    item = block("depth-fix", "bring the depth to L or less", None, "source", "out")
    depth(item), steps(item, tradeoff.FIX_STEPS), timeout(item)

    def run_fix(a):
        try:
            save(tradeoff.depth_fix(a.source, a.max_depth, a.step or tradeoff.FIX_STEPS, a.time), a.out)
        except DepthError as error:
            save(error.graph, a.out, error=str(error))
            return 1
    item.set_defaults(function=run_fix)
    item = block("shrink", "remove ANDs without going over depth L",
                 lambda a: save(tradeoff.shrink_under(a.source, a.max_depth, a.step or tradeoff.SHRINK_STEPS,
                                                      a.time), a.out), "source", "out")
    depth(item), steps(item, tradeoff.SHRINK_STEPS), timeout(item)
    item = block("critical-depth", "rebuild only the windows on over-long paths (experimental)",
                 lambda a: save(tradeoff.critical_depth(a.source, a.max_depth, a.size, a.count, a.time), a.out),
                 "source", "out")
    depth(item), timeout(item)
    option(item, "--size", type=int, default=8), option(item, "--count", type=int, default=200)

    item = block("sweep", "apply several steps to one graph in parallel, one output file each", None,
                 "source", "outdir")
    item.add_argument("--step", action="append", required=True)
    option(item, "--jobs", type=int), depth(item, False), timeout(item)

    def run_sweep(a):
        graph, out, budget = load(a.source), Path(a.outdir), search.Budget(a.time)
        out.mkdir(parents=True, exist_ok=True)
        done = search.parallel(lambda i: transforms.apply(graph, a.step[i], a.max_depth, budget.left()),
                               range(len(a.step)), a.jobs)
        for i, value in done:
            if isinstance(value, Exception):
                show(dict(step=a.step[i], error=str(value)))
            else:
                save(value, out / f"{i}.aig", step=a.step[i])
    item.set_defaults(function=run_sweep)

    item = block("pool", "snapshot store: add, list, get, best, pareto, random, latest", None)
    item.add_argument("action", choices=("add", "list", "get", "best", "pareto", "random", "latest"))
    item.add_argument("directory")
    item.add_argument("rest", nargs="*", help="add: graph files; get: id and output file")
    depth(item, False), seed(item)

    def run_pool(a):
        pool = search.Pool(a.directory)
        if a.action == "add":
            for path in a.rest:
                show(dict(id=pool.add(path, source=path), path=path))
        elif a.action == "get":
            if len(a.rest) != 2:
                raise ValueError("get needs an id and an output file")
            save(pool.get(int(a.rest[0])), a.rest[1])
        elif a.action in ("list", "pareto"):
            for entry in pool.entries() if a.action == "list" else pool.pareto():
                show(entry)
        else:
            entry = search.select(pool, a.action, random.Random(a.seed), a.max_depth)
            show(dict(entry, path=str(pool.path(entry["id"]))))
    item.set_defaults(function=run_pool)

    item = block("accept", "should a search move to the new graph? exit 0 yes, 1 no", None, "new", "current")
    option(item, "--rule", default="slack"), depth(item, False)

    def run_accept(a):
        answer = search.accept(a.rule, load(a.new), load(a.current), a.max_depth)
        show(dict(accept=answer))
        return 0 if answer else 1
    item.set_defaults(function=run_accept)

    item = block("start", "run a command in the background: start DIR -- COMMAND ...", None, "directory")
    item.add_argument("command", nargs=argparse.REMAINDER)

    def run_start(a):
        command = a.command[1:] if a.command[:1] == ["--"] else a.command
        if not command:
            raise ValueError("give the command after --")
        show(dict(pid=search.start(command, a.directory).pid, log=str(Path(a.directory) / "log")))
    item.set_defaults(function=run_start)
    block("status", "state and last log lines of a background job",
          lambda a: show(search.Job(a.directory).status()), "directory")
    block("stop", "stop a background job", lambda a: search.Job(a.directory).stop(), "directory")
    return top


def main(argv):
    if argv[:1] == ["words"]:
        return aigwords.main(argv[1:])
    args = parser().parse_args(argv)
    try:
        return args.function(args) or 0
    except (ToolError, ValueError, OSError, LookupError, SyntaxError, TypeError) as error:
        print(json.dumps(dict(error=str(error))), flush=True)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

Offline solver tools

Run abc, yosys, aig or cadical from PATH. For example, from Python
use subprocess.run(["abc", "-c", "read_aiger in.aig; strash; balance; write_aiger out.aig"],
check=True, capture_output=True).

ABC reads only binary AIGER (.aig). On an ASCII .aag file, read_aiger
prints "Wrong input file format" and the later commands see no network.
ABC exits with status 0 even when a command fails, so check=True does not
catch it: read ABC's output too. Convert ASCII first with
python3 -m aigtools --convert in.aag in.aig (it keeps only the ANDs
reachable from the outputs), or yosys -q -p 'read_aiger in.aag; write_aiger in.aig'.

ABC loads the standard aliases in /opt/src/abc/abc.rc at startup, so
resyn2, compress2rs, resyn2rs and the other aliases work directly. A .abc.rc in
the home or current directory, or an abc.rc in the current directory,
replaces it. abc -s skips all startup files, so the aliases are gone:
with -s, resyn2 fails with "unknown command". To use the aliases, leave
out -s, or with -s write the full commands that /opt/src/abc/abc.rc
defines for them. ABC9 commands keep their & prefix, for example
&deepsyn. Keep temporary files and outputs in /work.

ABC flows

ABC keeps two separate AIGs. Classic commands (strash, balance, rewrite,
resyn2, compress2rs, dch, if, print_stats, read_aiger, write_aiger) work on the
current network. Commands that start with & (&deepsyn, &if, &dch, &st, &b,
&sopb, &dsdb, &ps) work on a separate AIG. Move a network into it with &get
and back with &put. A command run on the wrong side fails with
"Empty network" or "There is no AIG". &if and &nf produce a mapping, not an
AIG. Commands that need one, such as &mfs, fail with "has no mapping. Run
&if"; run &if first. After &if, run &st to get a plain AIG again, or &put
and strash. write_aiger fails on a mapped network, so strash first.
"This command works only for strashed networks" means run strash before dch
or balance. map and &nf need a cell library, none is loaded, so
"Mapping has failed" and "Current library is not available" are expected.
Use if or &if, which map to LUTs, and a LUT level is a depth estimate.

Read the result with print_stats (and, lev) for the network and &ps for the
&-AIG. Lines below in this section are tested. Each reads in.aig and writes
out.aig in the current directory.

Area:

    abc -c "read_aiger in.aig; resyn2; compress2rs; compress2rs; write_aiger out.aig"
    abc -c "read_aiger in.aig; &get; &dch -f; &if -a -K 6; &mfs -e; &st; &put; compress2rs; write_aiger out.aig"
    abc -c "read_aiger in.aig; &get; &deepsyn -T 10; &put; write_aiger out.aig"

Depth:

    abc -c "read_aiger in.aig; dch -f; if -g -K 6; strash; balance; write_aiger out.aig"
    abc -c "read_aiger in.aig; &get; &sopb; &dsdb; &st; &b -d; &put; write_aiger out.aig"
    abc -c "read_aiger in.aig; &get; &dch -f; &if -g -K 6; &st; &put; write_aiger out.aig"

When a direct construction is too deep and a fully collapsed one is too
large, collapse locally and rebalance. &if -g and &sopb rebuild each small
cut as a balanced sum of products, &dsdb does the same with decomposition
structure. Run &dch before them to give more choices, then &st and &b to
restore a plain AIG, then an area command such as compress2rs to recover
size. Compare print_stats after each step and keep the best output file.
Results depend on the graph, so try several flows and keep the smallest
that meets your depth.

Long searches in the background

Each run_python call is a new Python process. Imports and variables do not
persist, and the interpreter is python3 (there is no python). A search that
may take minutes should run detached so that you can try other things. Start
it, write its logs and outputs in /work, and read them later instead of
waiting with time.sleep. &deepsyn -T N stops by itself after N seconds
(0 means no limit), -v prints progress to the log, -S sets the seed and
-A stops at an AND count.

    # begin-recipe start
    import subprocess
    for seed in (1, 2):
        cmd = (f"read_aiger /work/in.aig; &get; &deepsyn -T 10 -S {seed} -v; "
               f"&put; write_aiger /work/best{seed}.aig; print_stats")
        subprocess.Popen(["abc", "-c", cmd], stdout=open(f"/work/search{seed}.log", "w"),
                         stderr=subprocess.STDOUT, start_new_session=True)
    # end-recipe start

Later, in another run_python call

    # begin-recipe check
    import os
    for seed in (1, 2):
        lines = open(f"/work/search{seed}.log").read().splitlines()
        print(seed, "done" if os.path.exists(f"/work/best{seed}.aig") else "running")
        print("\n".join(l[:100] for l in lines[-2:]))
    # end-recipe check

The log shows the best And and Lev so far. The output file appears when the
search ends. Measure it with abc -c "read_aiger /work/best1.aig; print_stats".

For shared CUDA, write commands to a file and run aig -f flow.txt.
aig help lists every command and named flow, and aig help NAME shows
the options of one command or the steps of one flow; help and help NAME
do the same inside a script. Commands are
read, write, stats, balance (b), rewrite, refactor, dcrefactor, resub,
resyn2rs, cover, fraig, rewire, run, and checkpoint, restore, discard,
checkpoints. Named flows are kick3, qualrs, depthrs, cleanrs and polish.
Most commands accept --max-depth. A minimal flow is one command per line

    read in.aig
    stats
    balance
    rewrite
    stats
    write out.aig

--max-depth cannot pull a graph that is already too deep back under the
limit: a command given a limit below the current depth fails with
"--max-depth L is below the current depth D". Lower the depth first, then
recover ANDs within the limit. For a depth limit of 24 (tested):

    # begin-recipe depth
    read /work/deep.aig
    rewrite -d --rounds 0
    kick3 --max-depth 24
    stats
    write /work/fixed.aig
    # end-recipe depth

rewrite -d --rounds 0 trades ANDs for depth until the depth stops falling;
kick3 --max-depth L then removes ANDs without going above L. Rerun
polish --max-depth L until the ANDs stop falling.

For an interactive GPU session in Python

    from aigdriver import Session
    with Session("aig", "/work/in.aig", lock_path=None) as session:
        print(session.read_stats())

To build a tiny graph in Python with the included mockturtle binding

    from lab_aig import Graph
    g = Graph()
    a, b = g.input(), g.input()
    g.output(g.and_(a, g.not_(b)))
    print(g.ands)
    open("out.aig", "wb").write(g.aiger())

Building blocks and your own search

aigblocks is a set of small blocks that you combine into your own strategy:
transforms, constructors, measurements, local rewrites, depth/area tools and
the parts of a search. Nothing is fixed: pick the blocks, order, parameters,
acceptance rule and time split yourself, and edit any block. Every block takes
and returns aigtools.Aig graphs, never changes its input, and raises ToolError
when a tool fails. Most blocks do not check equivalence; call check() when you
need to. Blocks marked [new] are proposals that no earlier solver has used;
judge them by their results.

Transforms
  abc(g, "cmds", timeout)        any ABC commands (&-only commands are wrapped)
  recipe(g, name)                named flows in the dict RECIPES; add your own
  deepsyn(g, seconds, seed)
  gpu(g, "kick3", max_depth)     aig commands or flows, separated by ';'
  yosys(verilog_or_graph, passes, top)
  collapse(g, "strash"|"muxes"|"sop")
  apply(g, step, max_depth, timeout, seed)  step is a recipe name, "abc:...",
                                 "gpu:...", "deepsyn:SECONDS" or a function
Building from structure or truth tables (tables_of(g or "task") -> n, rows)
  from_task(flow)                truth-table graph of /task/function.py
  from_bdd(n, rows, order)       multiplexer graph
  from_davio(n, rows, order)     XOR/AND (Reed-Muller) graph
  from_sop(n, rows)              two-level cover; cubes(n, row) lists it
  from_shannon(n, rows, v, build)          split on one input
  from_symmetric(n, rows, group)           count a symmetric input group
  order_search(build_from_order, n, seconds)  search BDD/Davio input orders
  Gates(widths...)               the aigwords builder plus embed(graph)
Measure
  stats(g); check(g, ref="task" or a graph); score(g, limit)
  critical(g, limit)             slack of every gate against a depth limit
Local work
  cone(g, outputs); replace_outputs(g, outputs, part); merge(graphs, choose)
  window(g, gate, size) -> part, stitch(new_part or function)
  rewrite_windows(g, optimize, size, count)
Depth and area
  depth_fix(g, L); shrink_under(g, L, steps)
  critical_depth(g, L)           [new] rebuild only the over-long paths
Search parts
  Pool(dir): add, get, best, pareto, entries (every id can be resumed)
  select(pool, "best"|"random"|"pareto"|"latest", rng); parallel(fn, items, jobs)
  weighted(steps, history, rng)  [new] favour steps that have helped
  accept(rule, new, current, L)  [new] "strict", "equal", "slack:K" or a function
  Budget(seconds).left(), .expired(), .slice(fraction)   [new] slice
  start(argv, dir) -> Job; Job(dir).status(), .stop()    background commands

From a shell, python3 -m aigblocks list shows every block and recipe and
python3 -m aigblocks BLOCK -h one block, for example

    python3 -m aigblocks apply in.aig out.aig compress gpu:kick3 --max-depth 24
    python3 -m aigblocks from-bdd task start.aig --search 30
    python3 -m aigblocks sweep in.aig outdir --step compress --step remap-k6

Results print as JSON lines, one per result (merge and gates name the output
file first).
gpu() cannot bound a graph below its current depth, so it holds a deeper graph
to its own depth; use depth_fix to get under L.

Three ways to combine blocks (tested; change anything). Several different
starting graphs, a pool, and more effort on the most promising:

    # begin-recipe starts
    from aigblocks import *
    g = load("/work/in.aig")                      # or from_task()
    n, rows = tables_of(g)
    pool = Pool("/work/pool")
    for start_graph in (g, from_bdd(n, rows), from_sop(n, rows)):
        for step in ("compress", "remap-k6"):
            pool.add(apply(start_graph, step), step)
    for entry in sorted(pool.entries(), key=lambda e: e["ands"])[:2]:
        better = apply(pool.get(entry["id"]), "deepsyn:3")
        pool.add(better, "deepsyn", entry["id"])
    best = pool.get(pool.best()["id"])
    assert check(best, g)["equivalent"]
    best.write("/work/best.aig")
    # end-recipe starts

Get under a depth limit first, then recover area in parallel within it:

    # begin-recipe depthfirst
    from aigblocks import *
    g = load("/work/in.aig")
    L = g.depth - 2                               # use the task's limit
    fixed = depth_fix(g, L)
    steps = ["compress", "remap-k6", "gpu:kick3", "gpu:polish"]
    done = parallel(lambda s: shrink_under(fixed, L, [s], timeout=30), steps)
    best = min((h for _, h in done if not isinstance(h, Exception)), key=lambda h: h.ands)
    assert best.depth <= L and check(best, g)["equivalent"]
    best.write("/work/best.aig")
    # end-recipe depthfirst

Take each output from whichever graph does it best, then rewrite small windows:

    # begin-recipe parts
    from aigblocks import *
    g = load("/work/in.aig")
    h = merge([g, apply(g, "compress"), apply(g, "remap-k6"), from_sop(*tables_of(g))])
    h = rewrite_windows(h, lambda part: abc(part, "collapse; sop; fx; strash"), size=8, count=30)
    assert check(h, g)["equivalent"]
    h.write("/work/best.aig")
    # end-recipe parts

aigsearch is a complete search written only with these blocks, a Python script
to copy or edit rather than a black box. Its one-line form keeps the smallest
verified graph of depth at most L:

    python3 -m aigsearch /work/in.aig /work/out.aig --max-depth 24 --time 60

Change it from the command line: --step (your own step list, repeatable),
--aig (add GPU flows), --pick weighted, --accept strict|slack:K, --return-to
and --return-probability, --check best|end|never, --pool DIR with --keep
accepted and --resume ID (snapshots you can continue from), --seed, --jobs and
--config file.json. -h explains each. To change more, copy it and the blocks,
edit them and run from /work, where your copy takes priority:

    cd /work && cp -r /opt/python/aigsearch.py /opt/python/aigblocks . && python3 -m aigsearch -h

Run a long search detached and read its log (stderr shows each new best with
its snapshot id; the last stdout line is a JSON summary). The exit status is 1
when no graph within L was found and 2 when the input or a tool cannot be used
or no step completed. The result still needs the aigtools check against the
task.

Word-level components

When the function computes with fields (adds, compares, multiplies, counts,
shifts or selects), build the circuit from those operations with aigwords
instead of starting from truth tables. A word is a list of literals, least
significant bit first. Builder(8, 8) makes the input words in the order of the
packed input, so the first field is in the low bits. All components share one
structurally hashed graph, and their results can feed each other.

    from aigwords import Builder
    b = Builder(8, 8)
    x, y = b.words
    total, carry = b.add(x, y, arch="brent_kung")
    b.output(total, carry)       # output bits, in the order of the task
    g = b.aig()                  # an aigtools.Aig
    print(g.ands, g.depth)
    g.write("/work/sum.aig")     # g.check() compares it with /task

Single bits: b.and_, b.or_, b.xor, b.not_, b.mux(select, then, other),
b.all_, b.any_, b.parity (balanced trees over a list of bits); 0 and 1 are
the constants, b.constant(value, width) is a constant word and
b.extend(word, width, signed) resizes one.

    add(a, b, carry_in, arch)     -> sum, carry
    sub(a, b, arch)               -> difference, borrow (1 when a < b)
    negate_if(a, condition, arch) two's complement when condition is 1
    abs_(a, arch)                 magnitude of a signed word
    absdiff(a, b, signed, arch)
    add_many(words, width, arch, adder, signed)  sum of several words
    mul(a, b, signed, arch, adder)  full product
    popcount(bits, arch, adder)
    equal(a, b); less(a, b, signed, arch)
    min_(a, b, signed, arch); max_(a, b, signed, arch)
    mux_word(select, then, other); choose(select_word, words)
    decode(select_word, enable)   one-hot
    shift(a, amount, right, fill) fill "zero", "sign" or "rotate"
    priority(bits, lowest)        -> index, valid

Architectures trade area for depth. Adders (arch of add, sub, abs_, absdiff,
negate_if, and adder elsewhere): ripple, brent_kung, sklansky, kogge_stone.
mul and add_many: array, wallace, dadda. less, min_ and max_: ripple, tree.
popcount: compress, tree. For area, try ripple adders, dadda or array
multipliers and compress popcount first. For depth, try a prefix adder, dadda or
wallace with a prefix adder, and tree comparators. Which is best depends on the
widths and on the logic around the block, so compare g.ands and g.depth, then
run ABC on the result. A finished graph is limited to 16 inputs, 256
outputs and 100,000 ANDs, as in aigtools.

One component per call from a shell (input widths in order; -h lists the
operations):

    python3 -m aigwords mul /work/mul.aig --widths 8,8 --arch dadda --adder sklansky

To read, measure and check a graph against the task, use aigtools. It
reads ASCII or binary AIGER with symbols and comments, counts the ANDs
reachable from the outputs and the depth the way the verifier does, and
compares every input with /task/function.py. Its result only guides the
search; submit decides.

    from aigtools import Aig
    g = Aig.read("/work/best.aig")
    print(g.ands, g.depth, g.check())
    g.write("/work/clean.aag")  # reachable ANDs only, .aig for binary

From a shell, python3 -m aigtools /work/a.aig /work/b.aag prints one JSON
line per file with ands, depth, equivalent and the smallest counterexample.
When the depth is over the task's limit, check() and the JSON line add
depth_limit and a hint with the flow above.
python3 -m aigtools --convert in.aag out.aig converts between ASCII and
binary by the output suffix.

To get an equivalent starting graph without translating the function by
hand, run python3 -m taskaig /work/start.aig. It evaluates
/task/function.py on every input, builds the graph from the truth tables
with ABC and prints ANDs, depth and the depth limit as JSON. The graph is
correct by construction but usually far from small, and for complex
functions it can exceed the 100,000-AND limit; the exit status is then 1.
Check it with python3 -m aigtools, then optimize it further or build a
structural circuit. --flow replaces the
ABC commands that follow read_truth, for example --flow "strash; dc2".

To compile the C++ header and SAT example

    lsils-cxx /opt/src/lsils/example.cpp /opt/src/lsils/lib/abcsat/*.cpp -o /work/check
    /work/check

The include tree covers mockturtle, kitty, bill, lorina and percy.
Use the same wrapper for your own C++ source. A pybind11 example lives
in /opt/src/lsils/binding.cpp. NumPy is available in Python.

Changing a tool

Modifying a tool is practical and quick. The sources are in /opt/src:
abc (ABC, commands in abc/src/base/abci/abc.c), yosys, aig (the CUDA
optimizer, sources in aig/src), cadical, cli11 and lsils. The image keeps the
build trees, so copy them with cp -a (cp -r drops file times and makes
everything rebuild). After a change to one source file, rebuild recompiles
only that file and relinks: about 1 s for abc, 8 s for yosys and 11 s for aig
on 4 cores, measured in the real container. A full rebuild takes minutes.
Example: change the text of one ABC command, rebuild and run the new binary.

    # begin-recipe tool
    cd /work
    JOBS=${JOBS:-4}
    cp -a /opt/src /work/src
    sed -i 's/well-balanced AIG/well-balanced AIG (local build)/' src/abc/src/base/abci/abc.c
    rebuild abc /work/src /work/install "$JOBS"
    /work/install/bin/abc -c "balance -h"
    # end-recipe tool

The last line prints the changed usage text. The same steps work for the
other tools: edit a file under src/yosys or src/aig, then rebuild yosys or
rebuild aig. ABC does not track header dependencies: after editing a .h file,
touch the .c files that include it. Details below.

Offline edits and builds

Copy the sources before editing, with cp -a so file times are kept. The
copy includes the build trees of ABC, Yosys and aig, so rebuild only
compiles the files you changed (ABC does not track header changes: touch
the .c files that include an edited header). Set JOBS to the desired parallelism,
for example JOBS=$(nproc). In a single shell, run the setup and just the
rebuild commands you need.

    cd /work
    JOBS=$(nproc)
    cp -a /opt/src /work/src
    export LSILS_ROOT=/work/src/lsils
    export PATH=/work/install/bin:$PATH
    rebuild abc /work/src /work/install "$JOBS"
    export ABC=/work/install/bin/abc
    rebuild yosys /work/src /work/install "$JOBS"
    rebuild aig /work/src /work/install "$JOBS"
    (cd src/cadical && ./configure && make -j"$JOBS")
    lsils-cxx -O2 -shared -fPIC $(python3-config --includes) src/lsils/binding.cpp \
      -o "/work/lab_aig$(python3-config --extension-suffix)"

The base filesystem is read-only. Use the absolute paths under /work/install/bin
in later tool calls because shell environment changes are per process.
Set ABC to the absolute path of a modified abc before invoking Yosys. The
rebuild script is /usr/local/bin/rebuild. Edit a copy to change build flags.
Use /opt/eda/SHA256SUMS to check the supplied binaries. Input archives are
listed in /opt/src/SHA256SUMS.sources; abc and aig come from the aig-lab
branches of swear01/abc and swear01/AIG. No network access is needed to rebuild.

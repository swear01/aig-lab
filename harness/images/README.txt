Offline solver tools

Run abc, yosys, aig or cadical from PATH. For example, from Python
use subprocess.run(["abc", "-c", "read_aiger in.aig; strash; balance; write_aiger out.aig"],
check=True, capture_output=True). Use binary AIGER with ABC. To convert
an ASCII graph, run yosys -q -p 'read_aiger in.aag; write_aiger out.aig'.
ABC loads the standard aliases in /opt/src/abc/abc.rc at startup, so
resyn2, compress2rs, resyn2rs and the other aliases work directly. A .abc.rc in
the home or current directory, or an abc.rc in the current directory,
replaces it, and abc -s skips all startup files. ABC9 commands keep their
& prefix, for example &deepsyn. Keep temporary files and outputs in /work.

For shared CUDA, write commands to a file and run aig -f flow.txt.
The help command lists every command and named flow, and help NAME
shows the options of one command or the steps of one flow. Commands are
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

Offline edits and builds

Copy the sources before editing. Set JOBS to the desired parallelism,
for example JOBS=$(nproc). In a single shell, run the setup and just the
rebuild commands you need.

    cd /work
    JOBS=$(nproc)
    cp -r /opt/src /work/src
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
listed in /opt/src/SHA256SUMS.sources. No network access is needed to rebuild.

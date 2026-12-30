"""Model-free acceptance in a private, fresh broker. python -m harness.v4.probe BROKER SCRATCH [PLAN]"""
import base64
import json
import os
from pathlib import Path
import sys
import shlex
import threading
import time

from agentq import config
from agentq.broker import Broker
from agentq.client import Client
from agentq.docker import Docker
from agentq.freehand.isolation import PROBES
from agentq.server import Server
from agentq.store import Store
from bench.verify import verify


# Every general tool of the prompt solves something small; the two mapped circuits are checked by their own tools.
GENERAL = r"""
mkdir -p /work/general/build && cd /work/general
for name in python3 g++ cmake abc yosys cadical lsils-cxx aig; do command -v $name; done
printf 'aig 3 2 0 1 1\n6\n\002\002' > in.aig
abc -c 'read in.aig; strash; dc2; write_aiger abc.aig; cec in.aig abc.aig' | tee abc.log
grep -q 'Networks are equivalent' abc.log
printf 'module t(input a, b, output y); assign y = a ^ b; endmodule' > t.v
yosys -q -p 'read_verilog t.v; synth -flatten; aigmap; write_aiger yosys.aig'
head -c 12 yosys.aig; echo
printf 'p cnf 1 2\n1 0\n-1 0\n' > t.cnf
code=0; cadical -q t.cnf || code=$?; test $code -eq 20
cat > t.cpp <<'CPP'
#include <cstdio>
#include <mockturtle/networks/aig.hpp>
#include <mockturtle/algorithms/cleanup.hpp>
int main() {
  mockturtle::aig_network aig;
  auto a = aig.create_pi(), b = aig.create_pi();
  aig.create_po(aig.create_xor(a, b));
  aig = mockturtle::cleanup_dangling(aig);
  std::printf("mockturtle %u\n", aig.num_gates());
}
CPP
lsils-cxx t.cpp -o t && ./t | grep -x 'mockturtle 3'
printf 'cmake_minimum_required(VERSION 3.16)\nproject(t CXX)\nadd_executable(plain plain.cpp)\n' > CMakeLists.txt
echo 'int main() {}' > plain.cpp
cmake -S . -B build > /dev/null && cmake --build build > /dev/null && build/plain && echo cmake
aig run balance abc.aig --out engine.out && echo engine reads ABC output
rm -rf /work/general
"""


def probe(client, task, folder, general):
    def shell(command, background=False, blocked=False):
        out = client.run(task, os.urandom(8).hex(), ["sh", "-ec", command], background=background)
        if out["state"] != "done" or bool(out["exit"]) != blocked:
            raise RuntimeError(out)
        return out["output"].strip()

    for script in [*(v for k, v in PROBES.items() if k != "socket"), "test -S /var/run/docker.sock", f"test -e {shlex.quote(str(folder))}", "test -e /kit",
                   *([] if general else ["command -v abc || command -v yosys || command -v cadical"])]:
        shell(script, blocked=True)
    if general:
        print(shell(GENERAL), flush=True)
    for name in "balance rewrite refactor resub restructure fraig resyn2rs manual".split():
        assert shell(f"aig run --help {name}")
    print(shell(r"""
if test -f /sys/fs/cgroup/cpu.max; then
  cat /sys/fs/cgroup/cpu.max /sys/fs/cgroup/memory.max /sys/fs/cgroup/pids.max
else
  cat /proc/self/cgroup
fi
python3 -c 'import numpy'
make --version | head -1
PATH=/usr/bin:/bin g++ -dumpfullversion
printf 'aig 3 2 0 1 1\n6\n\002\002' > in.aig
cat > test.cpp <<'CPP'
#include <aig/flow.hpp>
static_assert(__cplusplus >= 202002L);
AIG_FLOW(example) {
  auto worker = flow.worker(flow.seed);
  for (unsigned round = 0; round < flow.epochs; ++round) {
    for (auto c : flow.starts()) {
      worker.load(c);
      worker.shrink(c.depth(), 0);
      worker.deepen(c.depth(), 1);
      worker.shake(1);
      flow.keep(worker.save());
      aig::Builder builder(2);
      builder.outputs.push_back(builder.gate(builder.input(0), builder.input(1)));
      flow.keep(builder.build());
    }
    flow.epoch();
  }
}
CPP"""))
    for error in ["bad-pass", "resub -Q", "search --memory-mib 1", "balance --seconds 0.000001"]:
        shell(f"aig run {error} in.aig --out error-{error.split()[0]}", blocked=True)
    expected = json.loads(Path("configs/baseline/relay/screen-engine.json").read_text())["engine"]["search"]
    listing = dict(item.split()[0].split("=") for item in shell("aig run search --settings").splitlines())
    assert all(float(listing[k]) == v for k, v in expected.items())
    state = lambda: client.call("GET", f"/tasks/{task}")
    for mode in "balance rewrite refactor resub restructure fraig resyn2rs test.cpp search".split():
        bg = mode == "search"
        extra = "--epochs 2" if mode == "test.cpp" else ""
        before = state()["cpu_seconds"]
        shell(f"aig run {mode} in.aig {extra} --out {mode}.out", bg)
        delta = state()["cpu_seconds"] - before
        report = json.loads(shell(f"cat {mode}.out/summary.json"))
        print(mode, delta, report, flush=True)
        assert not report["settings"]["sandbox"] and report["results"] and not state()["oom_kills"]
        if mode == "search":
            actual = report["steps"][0]["settings"]
            assert all(actual[k] == v for k, v in expected.items())
        if mode in ("test.cpp", "search"):
            assert delta >= report["cpu_seconds"] * .95 > 0
        for result in report["results"]:
            data = base64.b64decode(shell(f"base64 {mode}.out/{result['file']}"))
            assert verify(data, b"1000", dimensions=(2, 1))["equivalent"]
    shell("aig run balance in.aig --out balance.out", blocked=True)
    print(shell("cat /agentq/.calls"))
    print("passed", state())


def main(path, folder, plan=None):
    if not __debug__:
        raise RuntimeError("assertions required")
    os.umask(0o077)
    folder.mkdir()
    sock = folder / "broker.sock"
    cfg = config.load(path)
    plan = json.loads(Path(plan or "configs/agentq/v4.json").read_text())
    broker = Broker(cfg, Store(folder / "state.db"),
                    lambda cfg, key: Docker(cfg, key, **({"sock": os.environ["V4_API"]} if "V4_API" in os.environ else {})), folder)
    broker.backend.check()
    broker.recover()
    server = Server(str(sock), broker)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    stop = threading.Event()
    worker = threading.Thread(target=broker.serve, args=(stop,), daemon=True)
    worker.start()
    client = Client(sock)
    task = "probe"
    end = time.monotonic() + cfg["service"]["wait_seconds"]
    while not client.call("GET", "/status")["admitting"]:  # A new broker is closed until it has read the host's memory.
        if time.monotonic() > end:
            raise RuntimeError("the broker does not admit tasks")
        stop.wait(cfg["service"]["tick_seconds"])
    try:
        client.call("POST", "/tasks", id=task, image=plan["image"])
        try:
            probe(client, task, folder, "general_image" in plan)
        finally:
            client.call("POST", f"/tasks/{task}/finish")
    finally:
        stop.set()
        worker.join()
        server.shutdown()


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]).resolve(), *sys.argv[3:])

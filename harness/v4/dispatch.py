"""Model-free wiring check unless explicitly authorized. Private plan and outputs live outside git."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
from pathlib import Path
import platform
import shlex
import subprocess
import sys
import time
import uuid
from threading import Event

from agentq import config
from agentq.client import Client
from agentq.freehand import kit, run
from harness.baseline import git
from harness.common import dump, read


def derive(plan, root, host, authorization):
    cfg = run.load(Path(plan["base"]))
    if cfg["prompt"].count(plan["replace"]) != 1:
        raise ValueError("unexpected base prompt")
    cfg.update(purpose=plan["purpose"], authorization=authorization, seeds=plan["seeds"], image=plan["image"],
               prompt=cfg["prompt"].replace(plan["replace"], plan["with"]))
    cfg["scale"].update(start=host["start"], max=host["max"])
    cfg["rules"].update(stages="Full seed barrier across all hosts", engine_commit=plan["engine_commit"],
                        gate=dict(stop_percent=plan["stop_percent"]), trace_limit=plan["trace_limit"],
                        **({"shell": plan["shell"]} if "shell" in plan else {}))
    for name, path in cfg["cases"].items():
        if not Path(path).exists():
            cfg["cases"][name] = str(root / path)
    return cfg


@contextmanager
def connect(root, host, controller):
    directory = root / host["host"]
    broker = directory / "broker.json"
    config.load(broker)
    sock = directory / "q"
    if sock.exists():
        raise RuntimeError("broker socket already present")
    ssh = ["ssh", "-oBatchMode=yes", "-oExitOnForwardFailure=yes", "-oServerAliveInterval=30"]
    forward = host["forward"]
    target = str(root / ("q" + uuid.uuid4().hex)) if forward else str(sock)
    if forward:
        ssh += ["-L", f"{sock}:{target}"]
    cmd = [*host["worker"], hashlib.sha256(broker.read_bytes()).hexdigest(), target, "forward" if forward else controller, host["python"]]
    with subprocess.Popen([*ssh, host["host"], shlex.join(cmd)],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as link:
        try:
            if link.stdout.readline() != b"ready\n":
                raise RuntimeError("broker tunnel not ready")
            Client(sock).call("GET", "/status")
            yield
        finally:
            link.stdin.close()
            link.wait()
            sock.unlink(missing_ok=True)


def launch(root, host, seed):
    d = root / host["host"]
    out = root / host["prefix"]
    cmd = [sys.executable, "-B", "-m", "harness.v4.fleet", "--config", d / "config.json",
           "--broker-config", d / "broker.json", "--host", d / "facts.json", "--socket", d / "q",
           "--client-home", Path.home(), "--out", out, "--prefix", host["prefix"], "--seeds", str(seed),
           "--cases", *host["cases"]]
    if all((out / name / f"freehand-{seed}" / "run.json").exists() for name in host["cases"]):
        return
    with (d / f"{seed}.log").open("a") as log:
        subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, check=True)
    for name in host["cases"]:
        folder = out / name / f"freehand-{seed}"
        if not (folder / "run.json").exists() and (root / "quota.stop").exists():
            attempts = [read(p) for p in folder.glob("attempt-*/run.json")]
            if any(r["outcome"] == "invalid" or r.get("lost") or r.get("closed") == "infrastructure"
                   for r in attempts):
                raise RuntimeError("invalid attempt")
            continue
        row = read(folder / "run.json")
        if row["outcome"] != "complete" or row["audit"] or row["seed"] != seed:
            raise RuntimeError("incomplete seed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--plan", type=Path, default=Path("configs/agentq/v4.json"))
    parser.add_argument("--seeds", type=int, nargs="+", help="the stage to run now; default: all seeds of the plan")
    parser.add_argument("--launch", action="store_true", help="Start the authorized batch")
    args = parser.parse_args()
    os.umask(0o077)
    root = args.root.resolve()
    plan = read(args.plan)
    seeds = args.seeds or plan["seeds"]
    if len(set(seeds)) != len(seeds) or not set(seeds) <= set(plan["seeds"]):
        parser.error("--seeds must come from the plan")
    if args.launch and not plan["authorization"]:
        parser.error("this plan is not authorized")
    if args.launch and not set(seeds) <= set(plan["authorization"].get("seeds", plan["seeds"])):
        parser.error("these seeds are not authorized")
    hosts = read(root / "hosts.json")
    cases = [name for h in hosts for name in h["cases"]]
    controller = platform.node()
    if git("rev-parse", "HEAD") != (root / "pin").read_text().strip() or git("status", "--porcelain"):
        raise ValueError("unverified checkout")
    if args.launch:
        (root / "-".join(["started", *map(str, args.seeds or [])])).touch(exist_ok=False)
    for h in hosts:
        d = root / h["host"]
        cfg = derive(plan, root, h, plan["authorization"] or {})
        if len(set(x["prefix"] for x in hosts)) != len(hosts) or sorted(cases) != sorted(cfg["cases"]) or not h["cases"]:
            raise ValueError("partitions must cover all cases exactly once")
        hashes = {k: kit.digests(kit.case(Path(v))[1]) for k, v in cfg["cases"].items()}
        if hashes != read(root / "digests.json"):
            raise ValueError("task drift")
        dump(d / "config.json", cfg)
        run.load(d / "config.json")
        read(d / "facts.json")
    if not args.launch:
        with brokers(root, hosts, controller):
            print("Model-free checks passed")
        return
    for seed in seeds:
        while True:
            admit(root, plan)
            print(time.ctime(), seed, "starting", flush=True)
            with brokers(root, hosts, controller), ThreadPoolExecutor(max_workers=len(hosts)) as pool:
                list(pool.map(lambda h: launch(root, h, seed), hosts))
            if not (root / "quota.stop").exists():
                break
        (root / f"complete-{seed}").touch()


@contextmanager
def brokers(root, hosts, controller):
    """One tunnel per host. A pause can last days, so none stays open during it."""
    with ExitStack() as stack:
        for h in hosts:
            stack.enter_context(connect(root, h, controller))
        yield


def admit(root, plan):
    """Return once the subscription is below the stop. Read the counters again at each interval, whatever the reset time says."""
    marker = root / "quota.stop"
    while marker.exists() or not check_account(root, plan):
        marker.touch()
        print(time.ctime(), "subscription paused; waiting for next check", flush=True)
        Event().wait(plan["quota_retry_seconds"])
        if check_account(root, plan):
            marker.unlink()
            return


def check_account(root, plan):
    check = [sys.executable, "-B", "-c",
             "from pathlib import Path; from harness.v4.client import available; "
             "import json, sys; sys.exit(not available(Path(sys.argv[1]), json.loads(sys.argv[2])))",
             root, json.dumps(plan)]
    try:
        result = subprocess.run(check, timeout=plan["quota_timeout_seconds"])
        if result.returncode:
            print(time.ctime(), "subscription not confirmed", result.returncode, flush=True)
        return result.returncode == 0
    except subprocess.TimeoutExpired:
        print(time.ctime(), "subscription check timed out", flush=True)
        return False


if __name__ == "__main__":
    main()

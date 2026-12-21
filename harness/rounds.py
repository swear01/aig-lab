"""One coordinator-side link per host, using a local SQLite queue and a private SSH pipe."""

import argparse
import json
import os
from pathlib import Path
import re
import select
import signal
import socket
import subprocess
import sys

from bench import run
from harness import audit, cpu_host, preflight, round_results, round_worker, slots, smoke
from harness.common import ROOT, SUBMISSION_POLICY, assignments, dump, host_config, load_config, read
from harness.round_store import Store


def plan(path, host):
    if path.resolve().parent != ROOT / "configs/rounds":
        raise ValueError("expected a repository round policy")
    policy = read(path)
    if (policy["gpu_config"], policy["cpu_config"]) != (
            "configs/batches/e3-explore.json", "configs/batches/e3-cpu-overcommit.json"):
        raise ValueError("only ordinary three-model runs may join shared rounds")
    gpu, _ = load_config(ROOT / policy["gpu_config"])
    cpu, _ = load_config(ROOT / policy["cpu_config"])
    if (gpu["version"] != policy["version"] or cpu["version"] != policy["version"]
            or gpu["gpu"] != "shared" or cpu["gpu"] != "none" or set(gpu["models"]) != set(cpu["models"])
            or any(k in c for c in (cpu, gpu) for k in ("scheduling", "subscription_stop_percent"))
            or any(gpu[k] != cpu[k] for k in ("duration", "order", "depth", "task", "children", "image"))
            or any({k: v for k, v in m.items() if k != "billing"} !=
                   {k: v for k, v in cpu["models"][a].items() if k != "billing"} for a, m in gpu["models"].items())):
        raise ValueError("incompatible round profiles")
    digest = run.digest(host.encode())
    if digest in policy["gpu_hosts_sha256"]:
        config = ROOT / policy["gpu_config"]
    elif digest == cpu["cpu_layout"]["host_sha256"]:
        config = ROOT / policy["cpu_config"]
    else:
        raise ValueError("not a registered round host")
    cfg, profile = load_config(config)
    cfg = host_config(cfg, host)
    fields = ("heartbeat_seconds", "rpc_timeout_seconds", "worker_grace_seconds", "lease_seconds")
    if any(type(policy[k]) is not int or policy[k] <= 0 for k in fields):
        raise ValueError("invalid lease timing")
    pulse, timeout, grace, lease = (policy[k] for k in fields)
    if grace <= cfg["sample_seconds"] or pulse + 2 * len(cfg["cpusets"]) * timeout + grace >= lease:
        raise ValueError("lease too short for renewals and cancellation")
    return policy, config, cfg, profile


def select_slots(cfg, requested):
    """Choose whole registered slots on this host, preserving their configured order."""
    if requested is None:
        return cfg
    available = cfg["cpusets"]
    if (not isinstance(requested, list) or not requested or any(c not in available for c in requested)
            or len(set(requested)) != len(requested)):
        raise ValueError("expected distinct registered CPU slots")
    selected = [c for c in available if c in requested]
    if "cpu_layout" in cfg and selected != available:
        raise ValueError("the CPU-only layout requires all three slots")
    return dict(cfg, cpusets=selected, machines=[dict(m, cpusets=selected) if m["host"] == cfg["host"] else m
                                                for m in cfg["machines"]])


class Link:
    """Restrict each worker to tokens issued on this link and its registered slots."""

    def __init__(self, store, root, host, commit, cfg, profile):
        self.store, self.root, self.host = store, root, host
        self.commit, self.cfg, self.profile = commit, cfg, profile
        self.jobs = {}
        self.ready = False

    def request(self, event, **data):
        cfg = self.cfg
        if event == "ready":
            if self.ready:
                raise ValueError("worker already ready")
            if (data["commit"] != self.commit or data["host"] != self.host or data["version"] != cfg["version"]
                    or not re.fullmatch("[0-9a-f]{64}", data["cases_sha256"])):
                raise ValueError("wrong worker pin or host")
            self.cfg = select_slots(cfg, data["cpusets"])
            self.store.bind(self.commit, data["cases_sha256"])
            self.ready = True
            return {}
        if not self.ready:
            raise ValueError("worker has not passed preflight")
        if event == "claim":
            slot = data["cpuset"]
            if slot not in cfg["cpusets"]:
                raise ValueError("unregistered CPU slot")
            if (self.root / f"drain-{self.host}").exists():
                return dict(job=None)
            budget = cfg.get("host_guard", {}).get("overcommit", {}).get("max_retries")
            job = self.store.claim(self.host, slot, self.commit, cfg["version"], assignments(cfg).values(),
                                   pressure_budget=budget)
            if job:
                self.jobs[job["token"]] = job
            return dict(job=job)
        token = data["token"]
        if token not in self.jobs:
            raise ValueError("unrecognized assignment")
        job = self.jobs[token]
        number = job["round"]
        if event == "renew":
            self.store.renew(token)
            return {}
        if event == "complete":
            row = data["row"]
            expected = dict(submission_policy=SUBMISSION_POLICY,
                            model=cfg["models"][job["alias"]]["model"], effort=cfg["models"][job["alias"]]["effort"],
                            gpu=cfg["gpu"], mode="cpu" if cfg["gpu"] == "none" else "gpu",
                            memory_mib=self.profile["memory_mib"],
                            slot_type="P" if job["cpuset"] == cfg.get("cpu_layout", {}).get("p_cpus") else "E")
            if (set(row) - set(round_results.FIELDS) or not row.get("cpu_model")
                    or any(row.get(k) != v for k, v in expected.items()) or type(row.get("passed")) is not bool
                    or not re.fullmatch("[0-9a-f]{64}", row["run_sha256"])):
                raise ValueError("invalid audit evidence")
            self.store.complete(token, row)
            del self.jobs[token]
            try:
                round_results.export(self.store, number, self.root)
            except OSError as error:
                print(f"Round {number} stored. Retry export after {type(error).__name__}.", file=sys.stderr)
            return {}
        if event != "fail" or data["reason"] not in {"host_memory_pressure", "infrastructure_error"}:
            raise ValueError("invalid queue event")
        reason = data["reason"]
        self.store.fail(token, reason)
        del self.jobs[token]
        if reason == "host_memory_pressure" and "host_guard" in cfg:
            count = sum(f["alias"] == job["alias"] and f["case"] == job["case"]
                        and f["reason"] == reason and f["host"] == self.host
                        for f in self.store.failures(number))
            return dict(retry=count <= cfg["host_guard"]["overcommit"]["max_retries"])
        return dict(retry=False)


def serve(link, command):
    """Transport is stdio, normally via ssh -T. Never log the wire data."""
    if not command:
        raise ValueError("worker command required")
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
        try:
            while True:
                # Preflight runs before the first lease. Thereafter every RPC needs a reply
                # before the worker sends another line.
                if link.ready and not select.select([proc.stdout], [], [], link.store.lease_seconds)[0]:
                    raise TimeoutError("no worker heartbeat within the lease")
                line = proc.stdout.readline()
                if not line:
                    break
                try:
                    request = json.loads(line)
                except json.JSONDecodeError:
                    raise RuntimeError("worker sent invalid JSON") from None
                reply = link.request(**request)
                print(json.dumps(reply), file=proc.stdin, flush=True)
            status = proc.wait(timeout=link.store.lease_seconds)
        finally:
            try:
                proc.stdin.close()
            finally:
                if proc.poll() is None:
                    proc.kill()
        if status or not link.ready or link.jobs:
            raise RuntimeError(f"worker disconnected or stopped (exit {status})")


def exchange(timeout, event, **data):
    def expired(*_):
        raise TimeoutError("no coordinator response")

    previous = signal.signal(signal.SIGALRM, expired)
    try:
        signal.setitimer(signal.ITIMER_REAL, timeout)
        print(json.dumps(dict(event=event, **data)), flush=True)
        line = sys.stdin.readline()
        if not line:
            raise ConnectionError("coordinator disconnected")
        return json.loads(line)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def coverage(root, batch):
    """A queue's first cases are unknown until claim. Bind prior evidence to actual attempts."""
    identity = smoke.plan(root, batch)["identity"]
    identity["round_policy"] = batch["round_policy"]
    identity["cpusets"] = batch["cpusets"]
    plan = dict(identity=identity, first={}, covered_by=None)
    try:
        proof = read(smoke.index(root, batch["host"]))
        old = proof["batch"]
        if Path(old).name != old or old in ("", "..", root.name):
            return plan
        folder = root.parent / old
        audit.verify_hash(folder, "batch.json", proof["batch_sha256"])
        if (read(folder / "batch.json")["smoke"]["identity"] != identity
                or read(folder / "smoke-passed.json") != proof or proof["effective"] != identity["effective"]
                or set(proof["attempts"]) != set(batch["models"])):
            return plan
        for evidence in proof["attempts"].values():
            audit.verify_hash(folder, evidence["path"], evidence["sha256"])
            if (folder / evidence["path"]).with_name("infra_error").exists():
                return plan
        plan["covered_by"] = proof
    except (ValueError, OSError, TypeError, KeyError):
        pass
    return plan


def participate(root, batch, truth_dir):
    policy = batch["round_policy"]
    first, evidence = {}, {}

    def rpc(event, **data):
        if event == "complete":
            row = data["row"]
            alias = row["alias"]
            if not batch["smoke"]["covered_by"] and first.get(alias) == data["token"]:
                folder = root / "attempts" / data["attempt"] / row["label"]
                record = read(folder / "run.json")
                audit.check_infrastructure(folder, batch, record, alias)
                path = str((folder / "run.json").relative_to(root))
                audit.verify_hash(root, path, row["run_sha256"])
                evidence[alias] = dict(path=path, sha256=row["run_sha256"], effective=record["billing"]["effective"])
                if evidence.keys() == batch["models"].keys():
                    proof = dict(batch=root.name, batch_sha256=run.digest((root / "batch.json").read_bytes()),
                                 attempts=evidence, effective={k: v["effective"] for k, v in evidence.items()})
                    dump(root / "smoke-passed.json", proof)
                    dump(smoke.index(root, batch["host"]), proof)
        reply = exchange(policy["rpc_timeout_seconds"], event, **data)
        if event == "claim" and reply["job"]:
            job = reply["job"]
            first.setdefault(job["alias"], job["token"])
        if event == "fail":
            for alias in list(first):
                if first[alias] == data["token"]:
                    del first[alias]
        return reply

    rpc("ready", host=batch["host"], commit=batch["harness_commit"], version=batch["version"],
        cases_sha256=batch["cases_sha256"], cpusets=batch["cpusets"])
    return round_worker.work(root, batch, truth_dir, rpc, policy["heartbeat_seconds"])


def worker(args, policy, config, cfg, profile):
    preflight.check_interpreter(cfg)
    cfg = select_slots(cfg, args.slot)
    args.config = config
    args.out = args.out.resolve()
    args.truth_dir = args.truth_dir.resolve()
    args.references = args.references.resolve()
    if args.out.parent != Path("/var/tmp/aig-lab") or args.references.parent != args.out.parent / "refs":
        raise ValueError("use private batch and reference paths")
    layout = cfg.get("cpu_layout")
    slots.check_topology(profile, cfg["cpusets"], layout)
    if layout:
        if not os.sched_getaffinity(0) <= slots._cores(layout["reserve_cpus"]):
            raise ValueError("CPU-only dispatcher must run on reserved cores")
        if cpu_host.quiet(cfg) or not cpu_host.admit(cfg["host_guard"]):
            return os.EX_TEMPFAIL
    elif os.sched_getaffinity(0) != set().union(*map(slots._cores, cfg["cpusets"])):
        raise ValueError("GPU dispatcher must use the configured E-cores")
    args.out.mkdir(mode=0o700)
    with slots.batch_lock(args.out, "dispatch"):
        cfg = dict(cfg, round_policy=policy, round_policy_file=str(args.policy.resolve().relative_to(ROOT)))
        batch, cases = preflight.freeze(args, cfg, args.out)
        batch["references"] = [*batch["references"], "docs/protocol.md#共用輪次"]
        batch["smoke"] = coverage(args.out, batch)
        dump(args.out / "batch.json", batch)
        checks = preflight.check_image(args.out, batch, cases, profile)
        checks["batch"] = run.digest((args.out / "batch.json").read_bytes())
        dump(args.out / "checks.json", checks)
        reason = participate(args.out, batch, args.truth_dir)
    return 0 if reason == "drained" else os.EX_TEMPFAIL


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--policy", required=True, type=Path)
    sub = parser.add_subparsers(dest="action", required=True)
    launch = sub.add_parser("worker")
    launch.add_argument("--slot", action="append", help="use only these registered GPU host CPU slots, repeat per slot")
    for flag in ("out", "inputs", "truth-dir", "references", "manifest"):
        launch.add_argument("--" + flag, type=Path, required=True)
    for action in ("activate", "serve", "export"):
        command = sub.add_parser(action)
        command.add_argument("--queue", required=True, type=Path)
        if action == "serve":
            command.add_argument("--host", required=True)
            command.add_argument("command", nargs=argparse.REMAINDER)
        if action == "export":
            command.add_argument("--round", type=int, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    local = socket.gethostname().split(".")[0]
    host = getattr(args, "host", local)
    os.environ["AIG_HOST_1"] = host
    policy, config, cfg, profile = plan(args.policy, host)
    if subprocess.check_output(["git", "-C", str(ROOT), "status", "--porcelain"]):
        raise ValueError("use a clean pinned worktree")
    subprocess.run(["git", "-C", str(ROOT), "merge-base", "--is-ancestor", "HEAD", "origin/main"], check=True)
    if args.action == "worker":
        return worker(args, policy, config, cfg, profile)
    commit = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
    root = args.queue.resolve()
    if (run.digest(local.encode()) != policy["coordinator_sha256"] or root.parent != Path("/var/tmp/aig-lab")
            or root != Path(policy["queue"])):
        raise ValueError("use the designated coordinator's private disk")
    if args.action == "activate":
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    elif not (root / "queue.sqlite").is_file():
        raise ValueError("activate the merged pin before serving")
    store = Store(root / "queue.sqlite", lease_seconds=policy["lease_seconds"], seed=policy["seed"])
    if args.action == "activate":
        store.activate(commit, cfg["version"])
    elif args.action == "export":
        if not round_results.export(store, args.round, root):
            raise ValueError("round incomplete")
    else:
        link = Link(store, root, host, commit, cfg, profile)
        serve(link, args.command[1:] if args.command[:1] == ["--"] else args.command)


if __name__ == "__main__":
    raise SystemExit(main())

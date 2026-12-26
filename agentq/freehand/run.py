"""Let a strong model solve each case directly: one agent, one container and one budget per case and repeat.

    python3 -m agentq.freehand.run --config configs/agentq/freehand.json --broker-config BROKER.json \
        --host HOST.json --socket SOCKET --client-home DIR --out BATCH --seeds 101

Follows docs/protocol.md, "寫程式與直接解題". The output directory has the layout that harness.front_score reads.
Running it again with more seeds goes on with the same batch and skips finished runs.
"""

import argparse
import json
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid

from bench.verify import verify
from harness.baseline import git
from harness.baseline_batch import table
from harness.common import dump, read

from .. import agents, config
from ..client import Rejected
from . import kit
from .tools import front

ROOT = kit.ROOT
MODE = "freehand"
ADDRESS = "user@example.com"  # What a client is told instead of the account's address.
# Settings that could bill an API key or send requests past the subscription. Only the names are ever looked at.
PAID = re.compile(r"ANTHROPIC_(?!MODEL$|DEFAULT_|SMALL_)|CLAUDE_CODE_(USE_|SKIP_\w*AUTH|API_|OAUTH_|PROXY_|EXTRA_BODY)|\w*(HTTPS?|ALL)_PROXY$", re.I)
FIELDS = {"purpose": str, "authorization": dict, "billing": str, "rules": dict, "client": str, "model": str, "effort": str,
          "auto_compact_tokens": int, "system_prompt": str, "prompt": str, "isolation_prompt": str, "image": str,
          "scale": dict, "stagger_seconds": (int, float), "task_seconds": int, "hold_seconds": int, "watch_seconds": (int, float),
          "max_retries": int, "tools": dict, "budget": dict, "search": dict, "profiles": list, "seeds": list, "cases": dict}
# What a batch that solves the refused cases of another one must share with it.
SAME = "system_prompt", "prompt", "effort", "auto_compact_tokens", "image", "tools", "budget", "profiles", "seeds"
TEXTS = {"shell": str, "wait": str, "submit": str, "compute": str, "wrap_up": str, "closed": str, "grace_calls": int}
BUDGET = {"cpu_seconds": int, "output_tokens": int, "requests": int, "solve_seconds": int,
          "grace_seconds": int, "tail_process_seconds": int, "tail_task_seconds": int}


def load(path):
    cfg = json.loads(path.read_text())
    if not agents.typed(cfg, FIELDS) or not agents.typed(cfg["tools"], TEXTS) or not agents.typed(cfg["budget"], BUDGET) \
            or cfg["search"] and not agents.typed(cfg["search"], dict(settings=str, function=str)):  # {}: no search program.
        raise ValueError("configuration fields differ from the schema")
    agents.check_scale(cfg["scale"])
    if min(cfg["budget"].values()) <= 0 or cfg["billing"] != "subscription" or cfg["profiles"] != [MODE]:
        raise ValueError(f"budgets must be positive, billing must be subscription and profiles [{MODE!r}]")
    if not cfg["seeds"] or len(set(cfg["seeds"])) != len(cfg["seeds"]) or any(type(seed) is not int for seed in cfg["seeds"]):
        raise ValueError("seeds must be distinct integers")
    if not cfg["cases"] or any(not re.fullmatch(r"[A-Za-z0-9_-]+", name) or type(folder) is not str
                               for name, folder in cfg["cases"].items()):
        raise ValueError("cases must map names to folders")
    if cfg["client"] not in ("claude", "codex"):
        raise ValueError("unknown client")
    if "fable" in cfg["model"].lower():
        raise ValueError("disallowed model")
    return cfg


class Watched(agents.Run):
    """One agent with its budget. Limits ask the model to finish; only heavy computation is stopped."""

    def __init__(self, fleet, task, folder):
        super().__init__(fleet)
        self.task, self.folder, self.limits = task, folder, fleet.cfg["budget"]
        self.tokens, self.last, self.models, self.report = {}, None, set(), {}
        self.lock, self.ending = threading.Lock(), threading.Event()
        self.stop, self.compute, self.cut, self.lost = None, None, False, None
        self.checked = False  # Whether direct() has run.
        self.refusals, self.refused = 0, False  # Answers that the provider's safeguards stopped; whether the last one was.
        first = fleet.client.call("GET", f"/tasks/{task}")
        self.base = {name: first[name] for name in ("cpu_seconds", "solve_seconds")}
        self.used = dict(cpu_seconds=0, solve_seconds=0)
        self.write()
        self.thread = threading.Thread(target=self.watch, daemon=True)
        self.thread.start()

    def event(self, obj):
        if obj.get("type") == "stream_event":
            event = obj["event"]
            if event["type"] == "message_start":
                self.served(event["message"].get("model"))
                with self.lock:  # The watcher adds these numbers up.
                    self.last = event["message"]["id"]
                    self.tokens[self.last] = 0
            elif event["type"] == "message_delta" and self.last:
                self.refused = (event.get("delta") or {}).get("stop_reason") == "refusal"
                self.refusals += self.refused
                with self.lock:
                    self.tokens[self.last] = (event.get("usage") or {}).get("output_tokens") or 0
            else:
                return
            self.write()
            return
        if obj.get("type") == "system" and obj.get("subtype") == "init":
            self.direct()
        elif obj.get("type") == "system" and obj.get("subtype") == "model_refusal_fallback":
            self.served(obj.get("fallback_model"))
        elif obj.get("type") == "assistant":
            self.served(obj["message"].get("model"))
        elif obj.get("type") == "result":
            self.report = {name: obj.get(name) for name in ("modelUsage", "usage", "subagent_stats", "permission_denials",
                                                            "total_cost_usd", "duration_ms", "num_turns", "subtype", "address_seen")}
        super().event(obj)

    def served(self, model):
        """The client is set up never to change its model. If it does all the same, end it at once.
        An answer without a model name counts as a change, since nothing shows that it came from the right one."""
        if model != "<synthetic>":  # The client's own error messages.
            self.models.add(model)
            if model != self.fleet.cfg["model"] and self.proc:
                self.proc.kill()

    def direct(self):
        """Look at the environment that the client really runs with, after any wrapper."""
        try:
            data = Path(f"/proc/{self.proc.pid}/environ").read_bytes()
        except OSError:
            data = b""
        names = [item.split(b"=", 1)[0].decode(errors="replace") for item in data.split(b"\0")]
        self.checked = bool(names[0])
        if found := sorted(filter(PAID.match, names)):
            self.fleet.halt(f"the client could use paid access or another gateway: {found}", kill=True)
        elif not self.checked:
            self.fleet.halt("the client's environment cannot be read", kill=True)

    def spent(self):
        return self.used | dict(output_tokens=sum(self.tokens.values()), requests=len(self.tokens))

    def write(self):
        """Tell the tool server how things stand."""
        with self.lock:
            spent, now = self.spent(), time.time()
            if not self.stop:
                over = [name for name in ("output_tokens", "requests", "solve_seconds") if spent[name] >= self.limits[name]]
                self.stop = dict(reason=over[0], time=now, spent=spent) if over else None
            if not self.compute and spent["cpu_seconds"] >= self.limits["cpu_seconds"]:
                self.compute = dict(time=now, spent=spent)
            dump(self.folder / "budget.json", dict(spent=spent, stop=self.stop and self.stop["reason"], compute=bool(self.compute)))

    def watch(self):
        """Follow the container's clock and CPU time. A model request also changes the budget, through event()."""
        killed = None
        while not self.ending.wait(self.fleet.cfg["watch_seconds"]):
            if self.proc is None:
                continue  # The client has not started yet.
            try:
                state = self.fleet.client.call("GET", f"/tasks/{self.task}")
                self.used = {name: state[name] - self.base[name] for name in self.base}
                self.write()
                if self.compute and (killed is None or self.used["cpu_seconds"] - killed >= self.limits["tail_task_seconds"]):
                    # One command ends all others, including what they left in the background.
                    self.fleet.client.call("POST", f"/tasks/{self.task}/jobs", key=uuid.uuid4().hex, background=True,
                                           argv=["sh", "-c", "kill -9 -1"])
                    killed = self.used["cpu_seconds"]
                if self.stop and self.used["solve_seconds"] - self.stop["spent"]["solve_seconds"] >= self.limits["grace_seconds"]:
                    self.cut = True  # It was asked to finish long ago.
                    self.proc.kill()
                    return
            except (OSError, Rejected) as error:
                self.lost = repr(error)  # The client's own patience has run out.
                self.proc.kill()
                return

    def close(self):
        self.ending.set()
        self.thread.join()

    def audit(self):
        """What makes a finished run unusable, whatever its result."""
        cfg, usage = self.fleet.cfg, self.report.get("usage") or {}
        found = []
        models = self.models | set(self.report.get("modelUsage") or {})
        if models - {cfg["model"]}:
            found.append(f"other models: {sorted(map(str, models - {cfg['model']}))}")
        if any((usage.get("server_tool_use") or {}).values()):
            found.append("provider tools were used")
        if (self.report.get("subagent_stats") or {}).get("spawned"):
            found.append("helpers were started")
        if not self.checked:
            found.append("billing was not checked")
        return found


class Freehand(agents.Fleet):
    tools = "mcp__lab__shell", "mcp__lab__wait", "mcp__lab__submit"

    def __init__(self, cfg, socket, out, prefix, jobs, home, output_bytes, choose=None):
        super().__init__(cfg, socket, out, prefix, len(jobs), home=home)
        self.choose = choose  # Returns the runs of newly chosen cases, and whether more cases may still follow.
        self.jobs, self.chunk, self.followed = jobs, output_bytes - 64, {}
        self.kit, self.builds = kit.files(**cfg["search"]) if cfg["search"] else ({}, {})
        self.codex = cfg["client"] == "codex"
        if self.codex:
            self.tools = "shell", "wait", "submit"

    def more(self):
        if not self.choose:
            return False
        jobs, going = self.choose()
        self.jobs += jobs
        self.total = len(self.jobs)
        if going and not jobs:
            self.stop.wait(self.cfg["watch_seconds"])
        return bool(jobs) or going

    def pick(self, index):
        code, name, seed = self.jobs[index]
        folder = self.out / name / f"{MODE}-{seed}"
        attempt = 1 + len(list(folder.glob("attempt-*")))
        case, files = kit.case(ROOT / self.cfg["cases"][name])
        prompt = self.cfg["prompt"].format(**case, function=files["function.py"].decode().strip(),
                                           cpu_seconds=self.cfg["budget"]["cpu_seconds"])
        return f"{self.prefix}-{code}-{seed}-{attempt}", dict(
            name=name, seed=seed, prompt=prompt, case=case, files=files, folder=folder, attempt=folder / f"attempt-{attempt}")

    def prepare(self, task, spec):
        """Upload the files and build the search. The budget starts afterwards."""
        spec["attempt"].mkdir(parents=True)
        (spec["attempt"] / "truth").write_bytes(table(ROOT / self.cfg["cases"][spec["name"]]))
        for argv in (["sh", "-c", 'printf %s "$0" | base64 -d | tar xJ -C /', kit.pack(dict(kit=self.kit, task=spec["files"]))],
                     *(["sh", "-c", 'cd /kit && exec g++ "$@"', "sh", *args, "-o", name] for name, args in self.builds.items())):
            out = self.client.run(task, uuid.uuid4().hex, argv)
            if out["state"] != "done" or out["exit"]:
                raise RuntimeError(f"preparation failed: {out['state']} {out['reason']} {out['output']}")

    def command(self, task, spec):
        if self.codex:
            names = "model", "effort", "system_prompt", "auto_compact_tokens", "max_retries", "tools", "hold_seconds"
            settings = {name: self.cfg[name] for name in names} | dict(
                socket=str(self.socket), task=task, case=spec["case"], chunk=self.chunk, folder=str(self.out / "homes" / task),
                tail_process_seconds=self.cfg["budget"]["tail_process_seconds"])
            return [sys.executable, "-B", "-m", "agentq.freehand.codex", json.dumps(settings), str(spec["attempt"])]
        return agents.command(
            self.cfg, "agentq.freehand.tools", self.tools, AGENTQ_SOCKET=str(self.socket), AGENTQ_TASK=task,
            AGENTQ_TOOLS=json.dumps(self.cfg["tools"]), AGENTQ_HOLD=str(self.cfg["hold_seconds"]),
            FREEHAND_OUT=str(spec["attempt"]), FREEHAND_CASE=json.dumps(spec["case"]), FREEHAND_CHUNK=str(self.chunk),
            FREEHAND_SECONDS=str(self.cfg["budget"]["tail_process_seconds"])) + ["--include-partial-messages"]

    def environment(self, task):
        """Give each client its own copy of the home. The client tells the model the account's address, the working
        directory, the platform and the date; the first becomes a placeholder and the others can be switched off. Without the last switch
        the client fetches the account at its start, and then the model sees the real address in some runs.

        Codex gets few variables, so none can bill an API key. It keeps the user's login, which it renews in place, and
        is told to start without the user's instructions."""
        if self.codex:
            return {name: os.environ[name] for name in ("PATH", "LANG", "USER") if name in os.environ} | dict(
                HOME=str(self.home), PYTHONPATH=str(ROOT))
        home = self.out / "homes" / task
        home.mkdir(parents=True)
        for path in self.home.iterdir():
            if path.name not in (".claude.json", "cache"):
                (home / path.name).symlink_to(path.resolve())
        state = json.loads((self.home / ".claude.json").read_text())
        state["oauthAccount"]["emailAddress"] = ADDRESS
        (home / ".claude.json").write_text(json.dumps(state))
        return agents.environment(self.cfg, home) | dict(CLAUDE_CODE_DISABLE_ENVIRONMENT_INFO="1",
                                                         CLAUDE_CODE_DISABLE_CURRENT_DATE="1",
                                                         CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1")

    def hidden(self, task):
        """Whether the client still has the placeholder at its end. A model that knows the address may not say so.
        Codex does not give it to the model; there the whole conversation is searched for it."""
        if self.codex:
            return self.followed[task].report.get("address_seen") is False
        try:
            return read(self.out / "homes" / task / ".claude.json")["oauthAccount"]["emailAddress"] == ADDRESS
        except (OSError, ValueError, KeyError, TypeError):
            return False

    def follow(self, task, spec):
        self.followed[task] = run = Watched(self, task, spec["attempt"])
        return run

    def outcome(self, spec, run, code, late):
        """The rules are written out in the configuration. A poor circuit, or none, is a complete run."""
        if run.lost:
            return "infrastructure"
        if run.audit() and (run.checked or not (code or run.error)):  # A client may fail before it can be checked.
            return "invalid"
        run.cut |= late
        if run.cut or run.refused:  # The client ends with an error after a refusal.
            return "complete"
        return "infrastructure" if code or run.error else "complete"

    def solve(self, task, spec):
        try:
            return self.record(task, spec, super().solve(task, spec))
        except Exception as error:
            self.halt(f"infrastructure failure of {task}: {error!r}")
            raise
        finally:
            shutil.rmtree(self.out / "homes" / task, ignore_errors=True)

    def record(self, task, spec, row):
        if row["outcome"] == "not opened":
            return row
        run = self.followed[task]
        row |= dict(seed=spec["seed"], mode=MODE, attempt=spec["attempt"].name, spent=run.spent(), limits=run.limits,
                    address_hidden=self.hidden(task), stopped=run.stop, compute_spent=run.compute, cut=run.cut, audit=run.audit(), lost=run.lost,
                    refusals=run.refusals, refused=run.refused, client=run.report, final_text=run.text)
        row["front"] = self.front(spec)
        dump(spec["attempt"] / "run.json", row)
        if row["outcome"] == "complete":
            dump(spec["folder"] / "run.json", row)
        else:
            self.halt(f"{row['outcome']} of {task}: {row['audit'] or row['error'] or row['closed']}")
        return row

    @staticmethod
    def front(spec):
        """Verify every accepted circuit again from its file."""
        points = {}
        for path in sorted((spec["attempt"] / "circuits").glob("*.aig")):
            out = verify(path.read_bytes(), (spec["attempt"] / "truth").read_bytes(),
                         dimensions=(spec["case"]["inputs"], spec["case"]["outputs"]))
            if not out["equivalent"]:
                raise RuntimeError(f"a stored circuit is wrong: {path}")
            points.setdefault((out["depth"], out["ands"]), path.name)
        return [dict(depth=depth, ands=ands, equivalent=True, file=points[depth, ands])
                for depth, ands in front(points, spec["case"]["depth"])]


def settled(folder):
    """A complete run is never repeated, and an invalid one stays in the report as it is."""
    return (folder / "run.json").exists() or any(read(path)["outcome"] == "invalid" for path in folder.glob("attempt-*/run.json"))


def refused(batch):
    """The cases of a batch in which any run so far ended with a refusal, whatever its result, and whether all runs
    have ended. A case never leaves the choice, so asking until the batch has ended gives the same cases at any pace."""
    cfg, found, ended = read(batch / "batch.json")["config"], {}, True
    for name, folder in cfg["cases"].items():
        paths = [batch / name / f"{MODE}-{seed}/run.json" for seed in cfg["seeds"]]
        runs = [read(path) for path in paths if path.exists()]
        ended &= len(runs) == len(paths)
        if any(run["refused"] for run in runs):
            found[name] = folder
    return found, ended


def totals(out, cfg):
    """What the whole batch has used so far."""
    runs = [read(path) for path in sorted(out.glob(f"*/{MODE}-*/run.json"))]
    reasons = [run["stopped"]["reason"] for run in runs if run["stopped"]]
    attempts = [read(path) for path in sorted(out.glob(f"*/{MODE}-*/attempt-*/run.json"))]
    return dict(
        complete=len(runs), planned=len(cfg["cases"]) * len(cfg["seeds"]), without_circuit=sum(not run["front"] for run in runs),
        stopped={reason: reasons.count(reason) for reason in sorted(set(reasons))}, cut=sum(run["cut"] for run in runs),
        compute_spent=sum(bool(run["compute_spent"]) for run in runs),
        invalid=[run["task"] for run in attempts if run["outcome"] == "invalid"],
        refused=[run["task"] for run in runs if run["refused"]],
        refusals={run["task"]: run["refusals"] for run in attempts if run["refusals"]},
        **{name: dict(sum=sum(values), max=max(values)) for name in ("output_tokens", "requests", "cpu_seconds", "solve_seconds")
           if (values := [run["spent"][name] for run in runs])},
        queue_seconds=max((run["broker"]["queue_seconds"] for run in runs), default=0),
        nominal_usd=sum(run["client"].get("total_cost_usd") or 0 for run in runs))


def main(kind=Freehand):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--broker-config", required=True, type=Path, help="the file that the broker runs with")
    parser.add_argument("--host", required=True, type=Path, help="JSON facts about the execution host, for the record")
    parser.add_argument("--socket", required=True, type=Path)
    parser.add_argument("--client-home", required=True, type=Path, help="local HOME with a login; each client gets a copy")
    parser.add_argument("--out", required=True, type=Path, help="batch directory outside the repository")
    parser.add_argument("--prefix", required=True, help="start of each task id; neutral, since the container shows it")
    parser.add_argument("--seeds", required=True, type=int, nargs="+", help="the repeats to run now")
    parser.add_argument("--refused-in", type=Path, help="run only the cases with a refusal in this batch, which may still be running")
    parser.add_argument("--first", type=int, help="open only this many runs")
    parser.add_argument("--cases", nargs="+", help="run only these cases of the configuration, for a batch split over several hosts")
    args = parser.parse_args()
    cfg, broker, out = load(args.config), config.load(args.broker_config), args.out.resolve()
    first = None
    if "choice" in cfg["rules"] and kind is Freehand and not args.refused_in:
        parser.error("this batch needs --refused-in to choose its cases")
    if args.refused_in:
        first = args.refused_in.resolve()
        source = read(first / "batch.json")
        if differ := [name for name in SAME if cfg[name] != source["config"][name]]:
            parser.error(f"the two batches would work under different conditions: {differ}")
        if args.first:
            parser.error("--first cannot limit a batch that chooses its cases")
        cfg["search"] = source["config"]["search"]  # Checked below to give the same files.
        numbers = {name: number for number, name in enumerate(source["config"]["cases"], 1)}
        cfg["cases"] = read(out / "batch.json")["config"]["cases"] if (out / "batch.json").exists() else {}
        first = dict(batch=str(first), commit=source["commit"], model=source["config"]["model"])
    if out.is_relative_to(ROOT):
        parser.error("--out must be outside the repository")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,19}", args.prefix):
        parser.error("--prefix must be short and use only letters, digits and dashes")
    if args.cases and (args.refused_in or not set(args.cases) <= set(cfg["cases"])):
        parser.error("--cases must come from the configuration and cannot limit a batch that chooses its cases")
    if not set(args.seeds) <= set(cfg["seeds"]):
        parser.error("--seeds must come from the configuration")
    if not str(broker["images"].get(cfg["image"])).startswith("sha256:") or cfg["scale"]["max"] > broker["service"]["tasks"]:
        parser.error("the broker needs the image by its ID and room for all agents")
    os.umask(0o077)
    out.mkdir(parents=True, exist_ok=True)
    kits, _ = kit.files(**cfg["search"]) if cfg["search"] else ({}, {})
    if ("/kit" in broker["container"]["tmpfs_mib"]) != bool(kits):
        parser.error("the containers need /kit exactly when the batch has a search program")
    if first and kit.digests(kits) != source["kit"]:
        parser.error("the search program differs from that of the first batch")
    digest = lambda folder: kit.digests(kit.case(ROOT / folder)[1])
    record = dict(
        config=cfg, refused_in=first, broker=broker, commit=git("rev-parse", "HEAD"), dirty=bool(git("status", "--porcelain")),
        client_host=platform.node(), client_version=subprocess.check_output([cfg["client"], "--version"], text=True).strip(),
        execution_host=read(args.host), kit=kit.digests(kits),
        cases={name: digest(folder) for name, folder in cfg["cases"].items()})
    path = out / "batch.json"
    old = read(path) if path.exists() else dict(record, starts=[])
    if any(old[name] != record[name] for name in record):
        parser.error(f"the batch was started with another {[name for name in record if old[name] != record[name]]}")
    old["starts"].append(dict(time=time.strftime("%Y-%m-%dT%H:%M:%S%z"), seeds=args.seeds, cases=args.cases))
    dump(path, old)
    if not first:
        numbers = {name: number for number, name in enumerate(cfg["cases"], 1)}

    def runs(cases):
        return [(f"t{numbers[name]:02d}", name, seed) for seed in args.seeds for name in cases
                if not settled(out / name / f"{MODE}-{seed}")]

    def choose():
        """Add the cases refused since the last call. The record says once no more can follow."""
        chosen, ended = refused(args.refused_in)
        new = {name: folder for name, folder in chosen.items() if name not in cfg["cases"]}
        if new or ended != old.get("choice_ended"):
            cfg["cases"] |= new
            old["config"]["cases"] = dict(cfg["cases"])
            old["cases"] |= {name: digest(folder) for name, folder in new.items()}
            old["choice_ended"] = ended
            dump(path, old)
        return runs(new), not ended

    jobs = runs([name for name in cfg["cases"] if not args.cases or name in args.cases])
    if args.first:
        jobs = jobs[:args.first]
    fleet = kind(cfg, args.socket.resolve(), out, args.prefix, jobs, args.client_home.resolve(),
                 broker["service"]["output_bytes"], choose if first else None)
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: fleet.halt("interrupted", kill=True))
    summary = fleet.run() | dict(batch=totals(out, cfg))
    shutil.rmtree(out / "homes", ignore_errors=True)  # A client may write to its cache while it ends.
    dump(out / f"summary-{len(old['starts'])}.json", summary)
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()

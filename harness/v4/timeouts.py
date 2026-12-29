"""Read-only V4 broker audit. No command arguments, outputs, credentials or circuit data in the export."""
import argparse
from collections import Counter
from contextlib import closing
import ctypes
from datetime import datetime
import json
import os
from pathlib import Path
import re
import select
import sqlite3
import sys
import time


WARNING = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d+) WARNING ([\w.-]+): BackendError\('(?:GET|POST) "
                     r"(/(?:exec/[0-9a-f]+/(?:start|json)|containers/[^/]+/exec)): timed out'\)")
ACCESS = re.compile(r'"(?:GET|POST) /v[\d.]+(/exec/[0-9a-f]+/(?:start|json)) HTTP/[\d.]+" (\d+) ')


def warnings(lines):
    for line in lines:
        if "timed out" not in line:
            continue
        match = WARNING.match(line)
        if not match:
            continue
        stamp, task, path = match.groups()
        try:
            yield datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S,%f").timestamp(), task, path
        except ValueError:
            continue


def snapshot(worker, api):
    """Run where the worker logs and SQLite file reside, with the worker's local timezone."""
    events = list(warnings((worker / "log").read_text().splitlines()))
    paths = {path for _, _, path in events if path.startswith("/exec/")}
    responses = {}
    with api.open() as lines:
        for line in lines:
            hit = ACCESS.search(line)
            if hit and hit[1] in paths:
                responses.setdefault(hit[1], Counter())[hit[2]] += 1
    affected = {}
    with closing(sqlite3.connect((worker / "state.db").resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        for task in sorted({name for _, name, _ in events}):
            state, cpu, oom = db.execute("SELECT state,cpu,oom FROM tasks WHERE id=?", (task,)).fetchone() or (None, None, None)
            n, unique, exits = db.execute("SELECT count(*),count(DISTINCT key),count(CASE WHEN exit=97 THEN 1 END) "
                                          "FROM jobs WHERE task=?", (task,)).fetchone()
            jobs = dict(db.execute("SELECT state,count(*) FROM jobs WHERE task=? GROUP BY state", (task,)))
            affected[task] = dict(state=state, cpu=cpu, oom=oom, jobs=jobs, duplicate_keys=n-unique,
                                  exit97=exits, timeouts=[])
    for stamp, task, path in events:
        item = dict(stamp=stamp, phase=path.split("/")[-1])
        # Create responses are not uniquely attributable. Inspect may repeat intentionally.
        if path.endswith("/start"):
            item["http"] = responses.get(path, {})
        affected[task]["timeouts"].append(item)
    return dict(at=time.time(), tasks=affected)


def records(path):
    with path.open() as data:
        for line in data:
            if not line.endswith("\n"):
                break
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                row = None
            yield row if isinstance(row, dict) else {}


def transcript(path):
    """Only classify broker/tool error markers. Never export free text."""
    findings = Counter()
    complete = False
    if path.is_file():
        for event in records(path):
            if "type" not in event:
                findings["unknown"] += 1
                continue
            if event["type"] == "result":
                complete = True
            if event["type"] not in ("tool", "result"):
                continue
            text = str(event.get("result", ""))
            # Broad screen only. Manually check suspected user-program timeouts.
            if any(word in text for word in ("BackendError", "container runtime failed", "timed out",
                                             "exit code 97\n", "process vanished", "could not read the files:",
                                             "refused: 500", "broken reply")):
                findings["suspect"] += 1
            if event["type"] == "tool" and text.startswith("failed: out of memory"):
                findings["memory"] += 1
    return dict(complete=complete, flags=findings)


def annotate(root, data):
    dirs = {h[k]: root / h[k] for h in json.loads((root / "pool-hosts.json").read_text()) for k in ("prefix", "pool")}
    for task, item in data["tasks"].items():
        folder = dirs.get(task.split("-")[0]) if re.fullmatch(r"[a-zA-Z0-9_-]+", task) else None
        if folder is None:
            item["events"] = dict(complete=False, flags={"unknown": 1})
            continue
        item["events"] = transcript(folder / (task + ".jsonl"))
        file = folder / "runs.jsonl"
        if file.exists():
            for row in records(file):
                if row.get("task") == task:
                    # Attempt IDs include the retry index. Last status wins.
                    item["outcome"] = row.get("outcome")
                    cpu = (row.get("broker") or {}).get("cpu_seconds")
                    item["cpu_delta"] = cpu - item["cpu"] if cpu is not None and item["cpu"] is not None else None
    return data


def sustained(counts, minute, limits):
    return all(counts[minute - i] >= limits["per_minute"] for i in range(limits["consecutive_minutes"]))


def watch(log, limits):
    """Alert on a new sustained burst. Use the broker timezone and its non-rotating log."""
    libc = ctypes.CDLL(None, use_errno=True)
    start = time.time()
    counts = Counter()
    fd = libc.inotify_init1(os.O_CLOEXEC)
    if fd < 0:
        raise OSError(ctypes.get_errno(), "cannot initialize watch")
    try:
        with log.open() as stream:
            if libc.inotify_add_watch(fd, os.fsencode(log), 0x002 | 0x400 | 0x800) < 0:
                raise OSError(ctypes.get_errno(), "cannot watch broker")
            partial = ""
            while True:
                if not os.path.samestat(log.stat(), os.fstat(stream.fileno())):
                    raise RuntimeError("broker log moved")
                for chunk in stream:
                    line = partial + chunk
                    partial = ""
                    if not line.endswith("\n"):
                        partial = line
                        break
                    if line[23:].startswith(" ERROR "):
                        try:
                            stamp = datetime.strptime(line[:23], "%Y-%m-%d %H:%M:%S,%f").timestamp()
                        except ValueError:
                            continue
                        if stamp >= start:
                            print("broker error")
                            return
                    for stamp, _, _ in warnings([line]):
                        minute = int(stamp // 60)
                        counts[minute] += 1
                        if stamp >= start and sustained(counts, minute, limits):
                            print("sustained broker timeouts", datetime.fromtimestamp(stamp).isoformat())
                            return
                select.select([fd], [], [])
                os.read(fd, 65536)
    finally:
        os.close(fd)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("snapshot", "annotate", "watch"))
    parser.add_argument("path", type=Path)
    parser.add_argument("--api-log", type=Path)
    parser.add_argument("--limits", type=Path)
    args = parser.parse_args()
    if args.mode == "watch":
        if not args.limits:
            parser.error("watch requires --limits")
        watch(args.path, json.loads(args.limits.read_text()))
    else:
        if args.mode == "snapshot" and not args.api_log:
            parser.error("snapshot requires --api-log")
        result = snapshot(args.path, args.api_log) if args.mode == "snapshot" else annotate(args.path, json.load(sys.stdin))
        print(json.dumps(result))

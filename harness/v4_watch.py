"""Wait for a private run milestone or a report deadline. No provider or score access."""
import argparse
import ctypes
from datetime import datetime
import json
import os
from pathlib import Path
import select
import time


def counts(root, hosts, seeds):
    if (root / "pool-hosts.json").exists():
        hosts = json.loads((root / "pool-hosts.json").read_text())
    cases = [c for h in hosts for c in h["cases"]]
    return {s: [sum((root / prefix / c / f"freehand-{s}/run.json").is_file() for c in cases
                    for prefix in (h["prefix"], h.get("pool")) if prefix)
                for h in hosts] for s in seeds}


def watch(root, hosts, seeds, event, deadline):
    libc = ctypes.CDLL(None, use_errno=True)
    fd = libc.inotify_init1(os.O_CLOEXEC)
    if fd < 0:
        raise OSError(ctypes.get_errno(), "inotify")
    watched = set()
    try:
        while True:
            for path in [root, *(root / h["prefix"] for h in hosts)]:
                if path not in watched and path.is_dir():
                    # Creation, move and close-write. Watch before testing for an existing result.
                    if libc.inotify_add_watch(fd, os.fsencode(path), 0x188) < 0:
                        raise OSError(ctypes.get_errno(), str(path))
                    watched.add(path)
            now = time.time()
            if event == "pool":
                ready = (root / "pool.error").exists() or (root / f"complete-{seeds[-1]}").exists()
            elif event == "first":
                ready = all((root / h["prefix"] / "runs.jsonl").exists() for h in hosts)
            elif event == "failure":
                ready = (root / "quota.stop").exists() or (root / f"complete-{seeds[-1]}").exists()
                for h in hosts:
                    file = root / h["prefix"] / "runs.jsonl"
                    if file.exists():
                        for line in file.read_text().splitlines(keepends=True):
                            if line.endswith("\n") and json.loads(line)["outcome"] != "complete":
                                ready = True
            elif event == "time":
                ready = now >= deadline
            else:
                ready = (root / f"complete-{event}").exists()
            if ready:
                print(datetime.now().isoformat(), counts(root, hosts, seeds), flush=True)
                return
            if select.select([fd], [], [], max(0, deadline-now) if deadline else None)[0]:
                os.read(fd, 65536)
    finally:
        os.close(fd)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("event", help="first, failure, time or a seed")
    parser.add_argument("--at", type=datetime.fromisoformat)
    args = parser.parse_args()
    if (args.event == "time") != bool(args.at):
        parser.error("only time requires --at")
    if args.at and args.at.tzinfo is None:
        parser.error("include UTC offset")
    hosts = json.loads((args.root / "hosts.json").read_text())
    plan = json.loads(Path("configs/agentq/v4.json").read_text())
    if args.event not in {"pool", "first", "failure", "time", *map(str, plan["seeds"])}:
        parser.error("unexpected milestone")
    watch(args.root, hosts, plan["seeds"], args.event, args.at and args.at.timestamp())

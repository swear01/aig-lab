"""Copy one completed host batch and optionally remove its verified remote copy."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
import tempfile

BASE = Path("/var/tmp/aig-lab")


def checked_name(value):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value):
        raise ValueError("expected a single host or batch name")
    return value


def batch_dir(template, batch):
    root = Path(template.replace("<batch>", checked_name(batch)))
    if root != BASE / batch or "<batch>" not in template:
        raise ValueError("invalid private batch directory")
    return root


def completed(root, host, batch):
    if root.resolve(strict=True) != root:
        raise ValueError("unexpected symlink in batch path")

    def record(name):
        path = root / name
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError("expected regular batch metadata")
        return json.loads(path.read_bytes())

    data = record("batch.json")
    if data["id"] != batch or data["host"] != host:
        raise ValueError("archive belongs to another batch or host")
    progress = record("progress.json")
    if progress["pending"] != 0 or progress["active"] != [] or progress["halted"] is not False:
        raise ValueError("batch is active or halted")
    summary = record("summary.json")
    if not summary["planned"] or summary["planned"] != len(progress["done"]):
        raise ValueError("incomplete batch summary")


def inventory(root):
    entries = {}

    def visit(folder):
        for path in sorted(folder.iterdir()):
            name = path.relative_to(root).as_posix()
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                target = os.readlink(path)
                if os.path.isabs(target) or not path.resolve(strict=True).is_relative_to(root):
                    raise ValueError("archive link leaves batch")
                entries[name] = ["link", target]
            elif stat.S_ISDIR(mode):
                if path.is_mount():
                    raise ValueError("unexpected nested mount")
                entries[name] = ["directory"]
                visit(path)
            elif stat.S_ISREG(mode):
                digest = hashlib.sha256()
                with path.open("rb") as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        digest.update(chunk)
                entries[name] = ["file", digest.hexdigest()]
            else:
                raise ValueError("unexpected special file")

    visit(root)
    return entries


def checksum(entries):
    return hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest()


def remote(host, batch, expected=None):
    if socket.gethostname().split(".")[0] != host:
        raise ValueError("wrong remote host")
    root = BASE / checked_name(batch)
    if root.is_mount():
        raise ValueError("unexpected batch mount")
    completed(root, host, batch)
    entries = inventory(root)
    if expected is None:
        return entries
    if checksum(entries) != expected:
        raise ValueError("remote archive changed, retaining source")
    # Only the verified entries may be removed. Any extra file prevents rmdir.
    for name in sorted(entries, reverse=True):
        path = root / name
        if entries[name][0] == "directory":
            path.rmdir()
        else:
            path.unlink()
    root.rmdir()
    return expected


def request(host, batch, *args):
    # Send the trusted local collector via stdin, never import anything from the archive.
    command = ["ssh", "-oBatchMode=yes", host, "python3", "-I", "-B", "-", host, batch, *args]
    return json.loads(subprocess.check_output(command, input=Path(__file__).read_bytes()))


def collect(records, host, batch, remove_verified):
    host = checked_name(host)
    local = socket.gethostname().split(".")[0]
    machines = {m["host"]: m for m in records}
    if host == local or len(machines) != len(records) or not {host, local} <= machines.keys():
        raise ValueError("expected two distinct configured hosts")
    source = batch_dir(machines[host]["root"], batch)
    parent = batch_dir(machines[local]["root"], batch) / "hosts"
    if parent.resolve() != parent:
        raise ValueError("unexpected destination symlink")
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = parent / host
    entries = request(host, batch)

    def verify(folder):
        completed(folder, host, batch)
        if inventory(folder) != entries:
            raise ValueError("archive mismatch, retaining source")

    if target.exists():
        verify(target)
    else:
        with tempfile.TemporaryDirectory(dir=parent) as temp:
            stage = Path(temp) / "archive"
            subprocess.run(["rsync", "-rlt", "--safe-links", "-e", "ssh -oBatchMode=yes", "--",
                            f"{host}:{source}/", str(stage)], check=True)
            verify(stage)
            stage.rename(target)
    digest = checksum(entries)
    manifest = parent / f"{host}.manifest.json"
    with tempfile.NamedTemporaryFile(dir=parent, mode="w", delete=False) as stream:
        json.dump(dict(batch=batch, host=host, sha256=digest, entries=entries), stream)
    Path(stream.name).replace(manifest)
    if remove_verified:
        verify(target)
        if request(host, batch, digest) != digest:
            raise RuntimeError("remote removal not confirmed")
    return digest


def main():
    from harness.common import machines

    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--host", required=True)
    parser.add_argument("--batch", required=True)
    parser.add_argument("--remove-verified", action="store_true")
    args = parser.parse_args()
    records = machines(json.loads(args.config.read_bytes()))
    print(collect(records, args.host, args.batch, args.remove_verified))


if __name__ == "__main__":
    if sys.argv[0] == "-":
        print(json.dumps(remote(*sys.argv[1:])))
    else:
        main()

"""Content-addressed research trees and unmounted, per-container working copies."""

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _limits(policy):
    count, size = policy["max_files"], policy["max_bytes"]
    if any(type(n) is not int or n <= 0 for n in (count, size)):
        raise ValueError("invalid workspace budget")
    return count, size


def _check(path, mode, directory):
    if (not isinstance(path, str) or not path.isprintable() or "\\" in path
            or any(part in ("", ".", "..") for part in path.split("/"))
            or type(mode) is not int or not 0 <= mode <= 0o777
            or (mode & 0o700 != 0o700 if directory else not mode & 0o400)):
        raise ValueError("unsafe path or mode in research tree")


def _tree(root, policy):
    count, size = _limits(policy)
    if root.absolute() != root.resolve(strict=True) or not root.is_dir():
        raise ValueError("expected a real directory")

    def fail(exc):
        raise exc

    rows = []
    for folder, dirs, files, fd in os.fwalk(root, onerror=fail):
        for item in dirs + files:
            path = str((Path(folder) / item).relative_to(root))
            info = os.stat(item, dir_fd=fd, follow_symlinks=False)
            mode = stat.S_IMODE(info.st_mode)
            directory = stat.S_ISDIR(info.st_mode)
            _check(path, mode, directory)
            size -= len(path.encode())
            if len(rows) >= count or size < 0:
                raise ValueError("workspace exceeds snapshot budget")
            data = None
            if not directory:
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("links and special files are not allowed")
                with os.fdopen(os.open(item, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), "rb") as f:
                    if not os.path.samestat(info, os.fstat(f.fileno())):
                        raise ValueError("file changed during capture")
                    raw = f.read(size + 1)
                    size -= len(raw)
                    if size < 0:
                        raise ValueError("workspace exceeds snapshot budget")
                    data = base64.b64encode(raw).decode()
            rows.append([path, mode, data])
    return sorted(rows)


def _write(root, rows, policy):
    count, size = _limits(policy)
    root.mkdir(mode=0o700)
    if len(rows) > count:
        raise ValueError("too many workspace entries")
    for path, mode, payload in rows:
        _check(path, mode, payload is None)
        target = root / path
        raw = b"" if payload is None else base64.b64decode(payload, validate=True)
        size -= len(path.encode()) + len(raw)
        if size < 0:
            raise ValueError("workspace exceeds snapshot budget")
        if payload is None:
            target.mkdir()
        else:
            with target.open("xb") as stream:
                stream.write(raw)
        target.chmod(mode)


# Admission backstop for common leaks. Human review remains mandatory for semantics.
_PRIVATE = re.compile(
    r"(?i)(?:(?<![a-z0-9])ex[0-9]{3,}(?![a-z0-9])|[0-9a-f]{64}|\bsk-[a-z0-9_-]{16,}|-----BEGIN [^\n]*PRIVATE KEY"
    r"|(?:api[_-]?key|access[_-]?token|password)\s*[\"']?\s*[:=]|(?:^|\n)(?:aag|aig) \d+ \d+ \d+ \d+ \d+)")
_RESERVED = re.compile(
    r"(?i)(?:^|/)(?:\.git|\.ssh|\.codex|\.env(?:\..*)?|\.secrets|auth\.json|credentials(?:\.json)?"
    r"|run\.json|batch\.json|cases\.jsonl|trace\.jsonl|.*\.(?:truth|aag|aig|aiger|pem|key))$")


def _listing(rows, admit=False):
    items = []
    for path, mode, data in rows:
        raw = b"" if data is None else base64.b64decode(data, validate=True)
        try:
            text = raw.decode("utf-8") if admit else ""
        except UnicodeDecodeError as error:
            raise ValueError("snapshot requires reviewable UTF-8 sources") from error
        if admit and (_RESERVED.search(path) or _PRIVATE.search(path)
                      or b"\0" in raw or _PRIVATE.search(text)):
            raise ValueError("snapshot requires reviewable sources without private artifacts")
        items.append(dict(path=path, mode=mode, size=len(raw), sha256=None if data is None else _hash(raw)))
    return items


def content_hash(directory, policy):
    return _hash(_encode(_listing(_tree(directory, policy))))


def _manifest(rows, base):
    if not re.fullmatch(r"(?:sha256:)?[0-9a-f]{64}", base):
        raise ValueError("missing base image digest")
    return dict(base=base, files=_listing(rows, admit=True))


def _verified(store, snapshot_id, base, policy):
    if not re.fullmatch("[0-9a-f]{64}", snapshot_id):
        raise ValueError("invalid snapshot ID")
    folder = store / snapshot_id
    rows = _tree(folder / "files", policy)
    manifest = _manifest(rows, base)
    data = _encode(manifest)
    record = folder / "manifest.json"
    if (record.is_symlink() or not record.is_file() or _hash(data) != snapshot_id
            or record.stat().st_size != len(data) or record.read_bytes() != data):
        raise ValueError("snapshot integrity mismatch")
    return manifest, rows


def verify(store, snapshot_id, base, policy):
    return _verified(store, snapshot_id, base, policy)[0]


def freeze(source, store, base, policy):
    rows = _tree(source, policy)
    data = _encode(_manifest(rows, base))
    snapshot_id = _hash(data)
    if store.resolve() != store.absolute():
        raise ValueError("snapshot store contains a symlink")
    store.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = store / snapshot_id
    if not target.exists():
        with tempfile.TemporaryDirectory(dir=store) as tmp:
            folder = Path(tmp) / snapshot_id
            folder.mkdir(mode=0o700)
            _write(folder / "files", rows, policy)
            (folder / "manifest.json").write_bytes(data)
            folder.rename(target)
    verify(store, snapshot_id, base, policy)
    return snapshot_id


def _container(action, policy):
    # This runs under the solver UID. Neither a host directory nor a tool checkout is mounted.
    root = Path("/work")
    if action == "capture":
        try:
            rows = _tree(root / "environment", policy)
        except (ValueError, OSError, RuntimeError):
            rows = None
        sys.stdout.buffer.write(_encode(rows))
        return
    trees = json.load(sys.stdin.buffer)
    marker = root / ".probe"
    if marker.exists() or (root / "development").exists():
        raise ValueError("dirty workspace")
    index = []
    for name, rows in trees.items():
        _write(root / name, rows, policy)
        if _tree(root / name, policy) != rows:
            raise ValueError("staged tree mismatch")
        index.extend([str(root / name / path) for path, _, _ in rows])
    entry = root / "INDEX.txt"
    with entry.open("x", encoding="utf-8") as stream:
        stream.writelines(path + "\n" for path in index)
    if action == "probe":
        if (Path.home() != root or (root / ".codex").exists() or (root / "AGENTS.md").exists()
                or entry.read_text().splitlines() != index):
            raise ValueError("unexpected discovery environment")
        for item in index:
            if Path(item).is_file():
                Path(item).read_bytes()
        marker.touch(exist_ok=False)


def _exec(docker, name, deadline, policy, action, trees):
    from bench.run import remaining

    command = [*docker, "exec", "-i", name, "python3", "-I", "-S", "-B", "-c",
               Path(__file__).read_text(), action, _encode(policy).decode()]
    return subprocess.run(command, input=_encode(trees), timeout=remaining(deadline),
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True).stdout


def stage(docker, name, deadline, store, snapshot_id, base, policy, development=None, *,
          development_sha256=None, _probe=False):
    manifest, rows = _verified(store, snapshot_id, base, policy)
    trees = {"environment": rows}
    if development is not None:
        trees["development"] = _tree(development, policy)
        if development_sha256 is not None and _hash(_encode(_listing(trees["development"]))) != development_sha256:
            raise ValueError("unapproved development payload")
    elif development_sha256 is not None:
        raise ValueError("missing development payload")
    _exec(docker, name, deadline, policy, "probe" if _probe else "stage", trees)
    return manifest


def probe(docker, name, deadline, store, snapshot_id, base, policy, development=None):
    return stage(docker, name, deadline, store, snapshot_id, base, policy, development, _probe=True)


def capture(docker, name, deadline, destination, policy):
    rows = json.loads(_exec(docker, name, deadline, policy, "capture", None))
    if not isinstance(rows, list):
        raise ValueError("unsafe, unreadable or oversized candidate tree")
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        root = Path(tmp) / "candidate"
        _write(root, rows, policy)
        digest = content_hash(root, policy)
        if digest != _hash(_encode(_listing(rows))):
            raise ValueError("captured tree mismatch")
        if destination.exists():
            raise FileExistsError(destination)
        root.rename(destination)
    return digest


if __name__ == "__main__":
    _container(sys.argv[1], json.loads(sys.argv[2]))

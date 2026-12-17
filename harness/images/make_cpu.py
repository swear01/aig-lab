"""Package the reviewed ABC and Yosys payload on a local Python base."""

import json
from pathlib import Path
import re

from bench import run
from harness.images import build


def stage(args, layer):
    raw = args.manifest.read_bytes()
    manifest = json.loads(raw)
    if manifest["base"] != args.base:
        raise ValueError("base differs from reviewed manifest")
    files = manifest["sha256"]
    required = {"usr/local/bin/abc", "usr/local/bin/yosys", "usr/local/bin/yosys-core",
                "opt/eda/README.txt", "opt/eda/lib/ld-linux-x86-64.so.2"}
    if not required.issubset(files):
        raise ValueError("incomplete tool manifest")
    root = args.payload.resolve()
    for name, digest in files.items():
        if name not in required and not re.fullmatch(
                r"opt/eda/lib/lib[\w.+-]+\.so[.\d]*|usr/local/share/yosys/[\w-]+\.v", name):
            raise ValueError(f"unexpected tool file {name}")
        src = root / name
        if src.resolve() != src or not src.is_file():
            raise ValueError(f"expected a regular tool file {name}")
        data = src.read_bytes()
        if run.digest(data) != digest:
            raise ValueError(f"hash mismatch for {name}")
        dest = layer / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        executable = name.startswith("usr/local/bin/") or dest.name.startswith("ld-linux")
        dest.chmod(0o755 if executable else 0o644)
    share = layer / "opt/eda/share"
    share.mkdir()
    (share / "yosys").symlink_to("/usr/local/share/yosys")
    return {"manifest_sha256": run.digest(raw),
            **{key: manifest[key] for key in ("python", "abc", "yosys")}}


if __name__ == "__main__":
    cli = build.parser(__doc__)
    cli.add_argument("--payload", required=True, type=Path,
                     help="reviewed payload with opt/eda and usr/local subdirectories")
    cli.add_argument("--manifest", required=True, type=Path,
                     help="reviewed JSON with base, python, abc, yosys and sha256 by relative path")
    build.build(cli.parse_args(), stage)

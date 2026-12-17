"""Add an offline AIG optimizer and its reviewed runtime libraries to a CPU image."""

from pathlib import Path
import re
import subprocess

from bench import run
from harness.images import build

LAUNCHER = """#!/bin/sh
exec /opt/eda/lib/ld-linux-x86-64.so.2 --library-path /opt/aig:/opt/eda/lib /opt/aig/aig "$@"
"""
GUIDE = """Offline CUDA AIG optimizer

Use aig -f flow.txt (one command per line), or pass the commands via stdin.
For a binary AIGER input in.aig, a minimal command sequence is

read in.aig
stats
balance
rewrite
stats
write out.aig

Capture optimizer logs separately. Submit the file bytes with Python
sys.stdout.buffer.write(open('out.aig','rb').read()).
Use yosys or abc to convert RTL to binary AIGER. For a new tool copy or
replace the launcher in /work. The original image remains read only.
GPU optimizations may change gate counts or depth. Verify every candidate.
"""


def relocate(data, original, replacement, padding):
    old = original.encode()
    if len(old) < len(replacement) or old not in data:
        raise ValueError("missing or too short build path")
    return data.replace(old, replacement.ljust(len(old), padding))


def stage(args, layer):
    gpu = layer / "opt/aig"
    local = layer / "usr/local/bin"
    gpu.mkdir(parents=True)
    local.mkdir(parents=True)
    inputs = {}
    for src in [args.aig, *args.lib]:
        name = "aig" if src == args.aig else src.name
        if name in inputs or not re.fullmatch(r"aig|lib(cudart|gcc_s|stdc\+\+)\.so[.\d]*", name):
            raise ValueError(f"unexpected or duplicate runtime file {name}")
        data = src.read_bytes()
        inputs[name] = run.digest(data)
        dest = gpu / name
        dest.write_bytes(data)
        if not name.startswith("libcudart"):
            subprocess.run(["strip", "--strip-unneeded", dest], check=True)
        dest.chmod(0o755 if name == "aig" else 0o644)
    compiled = gpu / "aig"
    data = compiled.read_bytes()
    if args.cadical_dir:
        data = relocate(data, args.cadical_dir, b"/src/cadical/", b"/")
    if args.rpath:
        data = relocate(data, args.rpath, b"/opt/aig", b"\0")
    compiled.write_bytes(data)
    (local / "aig").write_text(LAUNCHER)
    (local / "aig").chmod(0o755)
    (gpu / "README.txt").write_text(GUIDE)
    (gpu / "README.txt").chmod(0o644)
    return {"input_sha256": inputs}


if __name__ == "__main__":
    cli = build.parser(__doc__)
    cli.add_argument("--aig", required=True, type=Path, help="trusted release executable")
    cli.add_argument("--lib", required=True, action="append", type=Path,
                     help="repeat with the libcudart, libgcc_s and libstdc++ SONAME paths")
    cli.add_argument("--cadical-dir", help="embedded CaDiCaL source directory prefix to redact after stripping")
    cli.add_argument("--rpath", help="exact embedded library search path to replace with /opt/aig")
    build.build(cli.parse_args(), stage)

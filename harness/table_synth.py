"""Synthesise circuits for a table of a few input bits, see harness/table_synth.cpp.

No model, clock or random seed is involved: the same request gives the same circuits on every host. The
engine is compiled with g++ on first use and kept in a private folder below the temporary directory.
"""

import functools
import hashlib
import os
from pathlib import Path
import struct
import subprocess
import tempfile

SOURCE = Path(__file__).with_name("table_synth.cpp")
FLAGS = ("-std=c++17", "-O2", "-march=native")
SETTINGS = ("tries", "tops", "nodes", "work", "total")


@functools.cache
def engine():
    name = hashlib.sha256(" ".join(FLAGS).encode() + SOURCE.read_bytes()).hexdigest()
    folder = Path(tempfile.gettempdir()) / f"aig-lab-table-synth-{os.getuid()}"
    folder.mkdir(mode=0o700, exist_ok=True)
    found = folder.lstat()
    if not folder.is_dir() or folder.is_symlink() or found.st_uid != os.getuid() or found.st_mode & 0o077:
        raise RuntimeError(f"{folder} must be a private folder of this user")
    binary = folder / name[:32]
    if not binary.exists():
        handle, new = tempfile.mkstemp(dir=folder)
        os.close(handle)
        subprocess.run(["g++", *FLAGS, "-o", new, str(SOURCE)], check=True)
        os.chmod(new, 0o700)
        os.replace(new, binary)
    return binary


@functools.lru_cache(maxsize=256)
def circuits(arrival, tables, slacks, settings):
    """[(slack, depth, outputs, gates)] for the slacks that worked.

    arrival has the level of every input. tables holds (on, off) for every output, integers whose bit x says
    that the output must be 1 or 0 for input x; rows in neither are free. A slack is the number of levels that
    a circuit may take beyond those that any function of these inputs needs, and may be negative. Literals
    count inputs from 1, then gates in order: 2 v is variable v and 2 v + 1 its inverse, 0 and 1 are constants.
    settings has the numbers of SETTINGS: orders tried per slack, first operands tried for three-input
    gates, most gates, and the most work per attempt and in total, in millions of 64-bit words compared."""
    n, size = len(arrival), max(8, (1 << len(arrival)) // 8)
    tries, tops, nodes, work, total = settings
    request = struct.pack(f"<8i{len(slacks)}i{n}i", n, len(tables), len(slacks), tries, tops, nodes, work, total,
                          *slacks, *arrival)
    request += b"".join(pair[k].to_bytes(size, "little") for k in (0, 1) for pair in tables)
    lines = subprocess.run([engine()], input=request, stdout=subprocess.PIPE, check=True).stdout.splitlines()
    result = []
    for line in lines:
        slack, depth, ands, *rest = map(int, line.split())
        outputs, gates = rest[:len(tables)], rest[len(tables):]
        assert len(gates) == 2 * ands
        result.append((slack, depth, outputs, list(zip(gates[::2], gates[1::2]))))
    return result

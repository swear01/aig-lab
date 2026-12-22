"""Offline evidence for the public IWLS and wide-input inventory."""
import argparse
from collections import Counter
import csv
import hashlib
import json
from pathlib import Path
import re
import runpy
import subprocess

from harness.common import ROOT, read
from harness.research import require, sha

CONFIG = ROOT / "configs/supplement/sources.json"


def census(src, ref):
    cfg = read(CONFIG)
    wide = Counter()
    for name, expected in cfg["wide"].items():
        path = src / "sygus" / name
        require(sha(path) == expected, "changed SyGuS spec")
        signature, = re.findall(r"^\(define-fun .*", path.read_text(), re.M)
        widths = re.findall(r"BitVec (\d+)", signature)
        require(set(widths) == {"32"} and len(widths) > 1, "unexpected bitvector")
        wide[str(sum(map(int, widths[:-1])))] += 1
    for year, rev in cfg["iwls"].items():
        require(read(src / f"tree{year}.json")["sha"] == rev, "changed contest revision")
    # Execute only tracked reference files, never a local shadow module.
    def git(*args):
        return subprocess.check_output(["git", "-C", ref, *args])

    require(git("rev-parse", "HEAD").decode().strip() == cfg["ref"], "changed ref commit")
    with (ROOT / "data/iwls-widths.csv").open() as stream:
        expected = {"ref/" + row["example"] + ".py" for row in csv.DictReader(stream)
                    if row["edition"] == "2026"} | {"ref/unified_ca.py"}
    tracked = set(git("ls-tree", "-r", "--name-only", "HEAD", "ref/").decode().splitlines())
    require(tracked == expected and not git("status", "--porcelain", "--", "ref/"), "reference coverage")
    for name in tracked:
        path = ref / name
        require(not path.is_symlink() and path.read_bytes() == git("show", "HEAD:" + name),
                "changed reference")
    prior, seen = set(), set()
    by_year = Counter()
    failures = []
    with (ROOT / "data/iwls-widths.csv").open() as stream:
        for row in csv.DictReader(stream):
            year, key = row["edition"], row["example"]
            require((year, key) not in seen, "duplicate inventory key")
            seen.add((year, key))
            part = {"2025/new": "2025", "2025/old": "2022", "2026": "truth"}.get(year, "")
            path = src / year[:4] / "benchmarks" / part / (key + ".truth")
            lines = path.read_bytes().splitlines()
            n, m = (int(row[k + "_bits"]) for k in ("input", "output"))
            require(len(lines) == m and all(len(line) == 1 << n and set(line) <= {48, 49}
                                            for line in lines), "invalid table")
            h = hashlib.sha256(b"\n".join(lines)).hexdigest()
            require(h == row["sha256_lf_no_final_newline"], "contest hash mismatch")
            by_year[year] += 1
            prior.add(h)
            if year == "2026":
                fn = runpy.run_path(str(ref / "ref" / (key + ".py")))["f"]
                values = [fn(i) for i in range(1 << n)]
                if not (all(type(v) is int and 0 <= v < 1 << m for v in values)
                        and all(bytes(48 + ((v >> j) & 1) for v in reversed(values)) == line
                                for j, line in enumerate(lines))):
                    failures.append(key)
    result = dict(rows=dict(by_year), distinct=len(prior), wide=dict(wide))
    require(result == cfg["counts"], "inventory count mismatch")
    return dict(result, ref_mismatches=failures)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sources", type=Path)
    parser.add_argument("ref", type=Path)
    args = parser.parse_args()
    result = census(args.sources, args.ref)
    print(json.dumps(result))
    require(not result["ref_mismatches"], "mismatched backtest reference")

"""Freeze private reference areas R for a batch's cases from the published IWLS 2026 VBS.

    python3 -m harness.refs --config configs/batches/NAME.json \
        --archive PATH/virtual_best_solver.tar.gz --out /var/tmp/aig-lab/refs/NAME.json

The archive holds one AIG per published VBS point, named <case>_<depth>.aig; its header gives
the AND count. R(D) is the smallest AND count among the points with depth <= D, because an
equivalent shallower graph also meets a higher limit. A case without such a point is an error;
nothing is filled in. The output is private: it must not reach the solver or the public repo.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile

from harness.common import ROOT, dump, load_config


def fronts(archive):
    """Return {case: [(depth, ands), ...]} sorted by depth, as the published VBS lists them."""
    points = {}
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar:
            match = re.fullmatch(r"(ex\d+)_(\d+)\.aig", Path(member.name).name)
            if not member.isfile() or not match:
                continue
            with tar.extractfile(member) as stream:
                header = stream.readline().split()
            if len(header) < 6 or header[0] != b"aig":
                raise ValueError(f"invalid VBS AIG header: {member.name}")
            points.setdefault(match[1], []).append((int(match[2]), int(header[5])))
    for case, front in points.items():
        front.sort()
        if any(d1 >= d2 for (d1, _), (d2, _) in zip(front, front[1:])):
            raise ValueError(f"repeated VBS depth: {case}")
    return points


def references(points, cases, depths):
    """R per case and depth limit; list the cases and limits the VBS does not cover."""
    refs, missing = {}, []
    for case in cases:
        for depth in depths:
            areas = [ands for level, ands in points.get(case, []) if level <= depth]
            if areas:
                refs.setdefault(case, {})[str(depth)] = min(areas)
            else:
                missing.append(f"{case}@{depth}")
    if missing:
        raise ValueError("no VBS point within the depth limit: " + ", ".join(missing))
    return refs


def git_commit(path):
    result = subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"], capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else None


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    out = args.out.resolve()
    if out.parent != Path("/var/tmp/aig-lab/refs") or out.exists():
        parser.error("write a new file under /var/tmp/aig-lab/refs/")
    cfg, _ = load_config(args.config)
    data = args.archive.read_bytes()
    record = dict(
        references=references(fronts(args.archive), cfg["order"], [cfg["depth"]]),
        rule="R(D) = min ANDs over VBS points with depth <= D",
        source=dict(archive_sha256=hashlib.sha256(data).hexdigest(),
                    archive_commit=git_commit(args.archive.resolve().parent),
                    config=str(args.config.resolve().relative_to(ROOT)),
                    generator_commit=git_commit(ROOT), argv=sys.argv))
    os.umask(0o077)
    out.parent.mkdir(mode=0o700, exist_ok=True)
    dump(out, record)
    print(json.dumps(dict(out=str(out), cases=len(record["references"]), **record["source"])))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

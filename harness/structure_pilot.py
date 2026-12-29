"""Run one arm in a fresh process; pass remaining relay_batch flags unchanged."""
from functools import partial
from pathlib import Path
import sys

from harness import relay_batch, structure_search
from harness.common import ROOT, dump, read


def main():
    path, menu, arm, folder = sys.argv[1:5]
    cfg = read(Path(path))
    if arm not in ("fixed", "search") or not cfg["charge_compile"]:
        raise ValueError("expected fixed/search and charged compilation")
    out = Path(folder)
    settings = out.with_suffix(".json")
    config = read(ROOT / cfg["base"]) | {k: cfg[k] for k in ("cases", "seeds", "cpu_seconds", "charge_compile")}
    dump(settings, config | dict(templates=cfg["menus"][menu], pilot=cfg, arm=arm))
    if arm == "search":
        relay_batch.compile_case = partial(structure_search.compile_case, cfg=cfg["search"])
    sys.argv[1:5] = ["--config", str(settings), "--out", str(out)]
    relay_batch.main()


if __name__ == "__main__":
    main()

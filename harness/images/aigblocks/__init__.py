"""Small building blocks for AIG synthesis and search. Combine them into your own strategy.

A graph is an aigtools.Aig (.ands, .depth, .write(path)). Blocks take graphs
and return new graphs; they never change their input. A failed tool raises
ToolError with the tool's output.

    from aigblocks import load, apply, check, Pool
    g = load("/work/in.aig")
    h = apply(g, "compress")              # a recipe, "abc:...", "gpu:..." or "deepsyn:5"
    assert check(h, g)["equivalent"]

Modules (copy the folder to /work to edit any of them):
    core        load, ToolError
    transforms  abc, recipe, deepsyn, gpu, yosys, collapse, apply
    construct   tables_of, from_task, from_bdd, from_davio, from_sop, from_shannon,
                from_symmetric, order_search, Gates
    measure     stats, check, critical, score
    local       cone, merge, replace_outputs, window, rewrite_windows
    tradeoff    depth_fix, shrink_under, critical_depth
    search      Pool, select, weighted, accept, Budget, start, Job, parallel

`python3 -m aigblocks list` prints every block and recipe; `python3 -m aigblocks
BLOCK -h` shows one block. /opt/python/aigsearch.py is a complete search built
only from these blocks.
"""

from .construct import (Gates, cofactors, cubes, from_bdd, from_davio, from_shannon, from_sop, from_symmetric,
                        from_task, order_search, symmetric_groups, tables_of)
from .core import Aig, DepthError, ToolError, load
from .local import cone, merge, replace_outputs, rewrite_windows, window
from .measure import check, critical, score, stats
from .search import Budget, Job, Pool, accept, parallel, select, start, weighted
from .tradeoff import critical_depth, depth_fix, shrink_under
from .transforms import AREA, DEPTH, GPU_FLOWS, RECIPES, abc, apply, collapse, deepsyn, gpu, recipe, yosys

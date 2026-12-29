from pathlib import Path
import tempfile
import unittest

from harness import function_aig as fa
from harness.baseline_batch import table
from harness.common import ROOT, read


class StructureTest(unittest.TestCase):
    def test_hook(self):
        case = ROOT / "data/relay/mul7"
        truth = table(case)
        config = read(ROOT / "configs/baseline/function.json")
        with tempfile.TemporaryDirectory() as tmp:
            first, second = (Path(tmp) / s for s in ("a", "b"))
            fa.compile_case(case, truth, config, first)
            seen = []

            def empty(source, spec, choices, graphs):
                seen.append(len(graphs))
                return ()

            fa.compile_case(case, truth, config, second, extra=empty)
            self.assertGreater(seen[0], 0)
            def contents(folder):
                return {p.name: p.read_bytes() for p in folder.iterdir()}
            self.assertEqual(contents(first), contents(second))

    def test_search(self):
        from harness import structure_search
        config = read(ROOT / "configs/baseline/function.json")
        cfg = read(ROOT / "configs/baseline/structure170.json")["search"] | {"steps": 10}
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("relay/mul7", "templates/smul6x8", "templates/square13"):
                case = ROOT / "data" / name
                out = Path(tmp) / case.name
                structure_search.compile_case(case, table(case), config, out, cfg=cfg)
                self.assertIn("structure", read(out / "triggers.json")["truth"])

"""Model-free capacity and generator contract checks."""
from pathlib import Path
import tempfile
import unittest

from harness import research_generator as gen


class Pool(unittest.TestCase):
    def test_disjoint_after_previous_exposure(self):
        g = gen.settings()
        eligible = [f for f in g['families'] if f not in g['development_only']]
        with tempfile.TemporaryDirectory() as d:
            exposure = dict(cases=[], families=[], truths=[])
            ledger = Path(d)/"ledger.json"
            gen.dump(ledger, {"prior":dict(heldout=[gen.token("family", x) for x in eligible[:9]],
                                          development=[gen.token("family", x) for x in g["development_only"]])})
            plan = dict(heldout_cases=18, iterations=1, stream=dict(development_per_round=30,
                        evaluation_per_round=15, final_cases=3))
            panels, spec = gen.layout(plan, exposure, ledger)
            self.assertEqual(len(panels["rounds"][0]["development"]), 30)
            self.assertGreaterEqual(len(spec["development"]), 30)
            self.assertGreaterEqual(len(spec["heldout"]), 18+g["reserve_families"])
            self.assertFalse(set(spec["heldout"]) & set(spec["development"]+eligible[:9]))

    def test_every_input_matters(self):
        from harness import stream_functions
        for family in gen.settings()["families"]:
            try:
                n, m, source, _, _ = stream_functions.describe(family, 5)
            except ValueError:
                continue
            ns = {}
            exec(source, ns)
            values = [ns['f'](x) for x in range(1 << n)]
            self.assertTrue(all(type(x) is int and 0 <= x < (1 << m) for x in values), family)
            for i in range(n):
                self.assertTrue(any(v != values[x ^ (1 << i)] for x,v in enumerate(values)), (family,i))

"""No provider calls. Exercise the independent Python/RTL oracle in the pinned tool image."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from bench import run
from harness import research as ctl, research_generator as gen
from harness.common import read, ROOT


class Generator(unittest.TestCase):
    def test_all_specs(self):
        g = gen.settings()
        for family in g["families"]:
            for w in g["widths"]:
                task, rtl = gen.make_task(family, w, read(ctl.BATCH)["depth"])
                n, m = run.dimensions(json.loads(task["case.json"]))
                self.assertIn("module top", rtl)
                env = {}
                exec(task["function.py"], env)
                for x in (0, 1, (1 << n)-1, (1 << (n-1))+1):
                    self.assertIn(env["f"](x), range(1 << m))

    def test_exact_counterexample(self):
        graph = b"aag 3 2 0 1 1\n2\n4\n6\n6 4 2\n"
        spec = dict(inputs=2, outputs=1, depth=1)
        self.assertEqual(gen.check_reference(b"1000"+graph, spec)[2]["ands"], 1)
        with self.assertRaisesRegex(ValueError, "input 0"):
            gen.check_reference(b"1001"+graph, spec)

    @unittest.skipUnless(os.getenv("AIG_GENERATOR_TEST_CPU"), "requires pinned Yosys image")
    def test_live_families(self):
        g = gen.settings()
        definition = read(ROOT / ctl.study_plan(True)["base_image"])
        image = next(i for i in definition["daemon_ids"] if not subprocess.run(
            ["docker", "image", "inspect", i], capture_output=True).returncode)
        with tempfile.TemporaryDirectory(dir=ctl.PRIVATE) as tmp:
            root = Path(tmp)
            docker, limits = run.local_docker(root, {"versions": {}}, image,
                                               ROOT / g["reference_resources"], os.environ["AIG_GENERATOR_TEST_CPU"])
            eligible = set()
            for family in g["families"]:
                for width in g["widths"]:
                    with self.subTest(family=family, width=width):
                        public, rtl = gen.make_task(family, width, read(ctl.BATCH)["depth"])
                        truth, graph, metrics = gen.synthesize(root / family / str(width), public, rtl, g,
                                                               docker, limits, image)
                        self.assertTrue(metrics["equivalent"])
                        if metrics["depth"] <= read(ctl.BATCH)["depth"]:
                            eligible.add(family)
            self.assertGreaterEqual(len(eligible - set(g["development_only"])), ctl.study_plan(True)["heldout_cases"])

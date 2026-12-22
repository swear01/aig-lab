import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from bench import run
from harness import research as ctl, research_generator as gen, source_xls as xls
from harness.common import ROOT, read
from harness.source_catalog import CONFIG


class SourceTest(unittest.TestCase):
    def test_contract(self):
        for row in read(CONFIG)["families"].values():
            for w in row["parameters"]:
                public, rtl = xls.task(row["function"], w, read(ctl.BATCH)["depth"])
                n, m = run.dimensions(json.loads(public["case.json"]))
                self.assertIn("module top", rtl)
                env = {}
                exec(public["function.py"], env)
                values = [env["f"](i) for i in range(1 << n)]
                self.assertTrue(all(0 <= v < 1 << m for v in values))
                for j in range(n):
                    self.assertTrue(any(v != values[i ^ (1 << j)] for i, v in enumerate(values)))
        with self.assertRaises(ValueError):
            xls.describe("missing", 3)

    @unittest.skipUnless(os.getenv("AIG_XLS_SOURCE") and os.getenv("AIG_GENERATOR_TEST_CPU"),
                         "requires archived DSLX and pinned reference image")
    def test_live(self):
        source, config = Path(os.environ["AIG_XLS_SOURCE"]).resolve(), read(CONFIG)
        xls.sources(source, config)
        g = gen.settings()
        depth = read(ctl.BATCH)["depth"]
        images = read(ROOT / ctl.study_plan(True)["base_image"])["daemon_ids"]
        image = next((i for i in images if not subprocess.run(
            ["docker", "image", "inspect", i], capture_output=True).returncode), None)
        self.assertIsNotNone(image, "missing reference image")
        with tempfile.TemporaryDirectory(dir=source) as tmp:
            root = Path(tmp)
            docker, limits = run.local_docker(root, {"versions": {}}, image,
                                               ROOT / g["reference_resources"], os.environ["AIG_GENERATOR_TEST_CPU"])
            for row in config["families"].values():
                name = row["function"]
                for w in row["parameters"]:
                    with self.subTest(name=name, w=w):
                        public, rtl = xls.task(name, w, depth)
                        truth, _, metrics = gen.synthesize(root / name / str(w), public, rtl, g, docker, limits, image)
                        self.assertTrue(metrics["equivalent"])
                        xls.oracle(source, config, root, name, w, truth)

    def test_coverage(self):
        cfg = read(CONFIG)
        self.assertCountEqual(sum(cfg["excluded_template_groups"].values(), []), gen.settings()["families"])
        self.assertEqual(cfg["original"] + cfg["supplement"], read(ctl.CONFIG / "fleet.json")["pairs"])
        self.assertEqual(len(cfg["wide"]), 15)

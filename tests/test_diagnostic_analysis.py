from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import unittest

from harness import diagnostic_analysis as analysis


class Analysis(unittest.TestCase):
    def test_deadline(self):
        curve = [(1,45),(11,41),(99,37)]
        self.assertEqual(analysis.crossing(curve,42,11),11)
        self.assertIsNone(analysis.crossing(curve,38,98))
        self.assertEqual(analysis.best_at(46,curve,11),41)
        self.assertEqual(analysis.best_at(46,curve,0),46)

    def test_blind(self):
        rows=[dict(stalled=False),dict(stalled=True)]
        tags=dict(strategies={"local":[0]},custom={},modified={},post_stall={"uncertain":[1]})
        analysis.validate_tags(rows,tags)
        for value in [0,2,-1,True]:
            with self.assertRaises(ValueError):
                analysis.validate_tags(rows,dict(tags,post_stall={"evidence":[value]}))

    def test_block_contrasts(self):
        block={"origin-neutral":{"target":0}, "origin-reminder":{"target":0},
               "current-neutral":{"target":0},"current-reminder":{"target":1}}
        r=analysis.effects([block,block],["target"])["target"]
        self.assertEqual(r["environment"]["mean"],.5)
        self.assertEqual(r["reminder"]["mean"],.5)
        self.assertEqual(r["interaction"]["mean"],1)
        self.assertEqual(r["interaction"]["positive"],2)

    def test_incomplete_contrast(self):
        rows = [dict(zip(("origin-neutral","origin-reminder","current-neutral","current-reminder"),
                         ({"x":v} for v in values))) for values in ((0,1,3,6),(1,None,1,2))]
        r = analysis.effects(rows, ["x"])["x"]
        self.assertEqual(r["environment"]["mean"],4)
        self.assertEqual(r["reminder"]["mean"],2)
        self.assertEqual(r["interaction"]["dropped"],1)

    def test_tag_shape(self):
        for labels in ({"local":[]},{"unknown":[0]}):
            with self.assertRaises(ValueError):
                analysis.validate_tags([dict(stalled=True)],dict(strategies=labels,custom={},modified={},post_stall={}))

    def test_supplement(self):
        cpu = dict(seeds=[1], seconds=20, checkpoints=[1])
        reg = dict(plan=dict(cpu=cpu,start_ands=46, target=42,secondary=38,
                             source_areas={"origin":50},graphs_per_source=1))
        def panel(root, reg, extra):
            name = "accelerated" if extra else "core"
            row = dict(job={"arm":"origin"},slot="4",cpu=20,candidates=40 if extra else 20,
                       sibling_busy=0,trace=[[11,42]] if extra else [[21,42]],branch="not_applicable")
            return {("a",name,1):row},{},{}
        with TemporaryDirectory() as tmp, patch.object(analysis,"cpu_panel",panel):
            root = Path(tmp)
            for name in ("cpu","speed"):
                (root/name).mkdir()
                analysis.dump(root/name/"batch.json",dict.fromkeys(
                    ("commit","host","cpu_model","profile","core","header","guest"),"same"))
            r = analysis.cpu_report(root,reg,True)["groups"]["all"]
            self.assertIsNone(r["arms"]["core"]["target_time"]["mean"])
            self.assertEqual(r["arms"]["core"]["target"]["mean"],0)
            c = r["contrasts"]["accelerated minus core"]
            self.assertEqual(c["target"]["mean"],1)
            self.assertEqual(c["candidates_per_cpu"]["mean"],1)

    def test_mask_and_resume(self):
        cfg = dict(note="NOTE.txt",neutral="no hint",reminder="a hint",stall_seconds=10)
        reg = dict(plan=dict(behavior=cfg))
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root/"c"
            folder.mkdir()
            path = folder/"solver.py"
            path.write_text("import pearl\n# a hint")
            rec = dict(start=0,calls=[
                dict(start=6,end=7,status="passed",tool="submit",verdict=dict(ands=60)),
                dict(id="c",start=12,end=20,status="executed",tool="run_python",
                     artifacts={"solver.py":analysis.sha(path)})])
            with patch.object(analysis,"sessions",return_value=[(0,None,root,rec)]):
                analysis.blind(root,reg)
                f, = (root/"blind").glob("*.json")
                self.assertFalse(analysis.read(f)[0]["stalled"])
                self.assertNotIn("pearl",f.read_text())
                self.assertNotIn("a hint",f.read_text())
                f.unlink()
                analysis.blind(root,reg)
                self.assertTrue(f.is_file())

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
        rows=[dict(stalled=False,executed=True),dict(stalled=True,executed=False)]
        tags=dict(strategies={"local":[0]},custom={},modified={},post_stall={"uncertain":[1]})
        analysis.validate_tags(rows,tags)
        for value in [0,1,2,-1,True]:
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
        for labels in ({"local":[]},{"unknown":[0]},{"other":[0]}):
            with self.assertRaises(ValueError):
                analysis.validate_tags([dict(stalled=True,executed=False)],dict(strategies=labels,custom={},modified={},post_stall={}))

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
                analysis.blind(root,reg,"v1")
                f, = (root/"blind").glob("*.json")
                self.assertFalse(analysis.read(f)[0]["stalled"])
                self.assertNotIn("pearl",f.read_text())
                self.assertNotIn("a hint",f.read_text())
                with self.assertRaisesRegex(ValueError,"changed evidence"):
                    analysis.blind(root,reg,"v2")
                f.unlink()
                analysis.blind(root,reg,"v1")
                self.assertTrue(f.is_file())

    def test_behavior_lock(self):
        plan = dict(target=42, secondary=38, source_areas={"origin":0,"current":1},
                    behavior=dict(blocks=1, note="file",reminder="hint", neutral="none",stall_seconds=10))
        reg = dict(plan=plan,seed=1,order=analysis.blocks(plan,1))
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaisesRegex(ValueError,"run blind"):
                analysis.behavior_report(root,reg,"v1")
            analysis.dump(root/"projection.json",{})
            records = []
            for i, arm in enumerate(reg["order"]):
                folder = root/f"session-{i:02d}"
                (folder/"model").mkdir(parents=True)
                analysis.dump(folder/"model/run.json",dict(calls=[],start=0,
                    cgroup={"usage_usec":10},cgroup_start={"usage_usec":0}))
                analysis.dump(folder/"usage.json",[dict(label="model", state="verified",passed=True,
                    ands=41 if arm[0]=="origin" else 43, seconds=1,stop="auto",total=50,token_status="partial" if i==0 else "complete")])
                records.append(dict(name=folder.name,files={k:analysis.sha(folder/k)
                               for k in ("usage.json","model/run.json")}))
            analysis.dump(root/"behavior.json",dict(fixed=analysis.digest(reg),completed=records,
                                                   cost_review=analysis.sha(root/"projection.json")))
            analysis.blind(root,reg,"v1")
            tags = {f.stem:dict(strategies={},custom={},modified={},post_stall={})
                    for f in (root/"blind").glob("*.json")}
            analysis.dump(root/"annotations.json",tags)
            r = analysis.behavior_report(root,reg,"v1")
            self.assertEqual(r["contrasts"]["target"]["environment"]["mean"],-1)
            self.assertEqual(r["contrasts"]["tokens"]["environment"]["dropped"],1)
            with self.assertRaisesRegex(ValueError,"changed blind version"):
                analysis.behavior_report(root,reg,"v2")
            analysis.dump(root/"blind-key.json",{})
            with self.assertRaisesRegex(ValueError,"code table"):
                analysis.behavior_report(root,reg,"v1")

    def test_cpu_registration(self):
        cpu = dict(slots=[[2,3]],host="fixture",seeds=[9],solvers=["core"],order_seed=1,
                   seconds=10,restart={"entry_ands":42})
        plan = dict(cpu=cpu,source_areas={"origin":0})
        reg = dict(plan=plan)
        frozen = dict(graphs={"origin":[dict(file="g",structure="mock")]})
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root/"cpu"
            attempt = folder/"g-core-9-long"
            attempt.mkdir(parents=True)
            (root/"pool").mkdir()
            analysis.dump(root/"pool/frozen.json",frozen)
            schedule = analysis.runner.schedule(frozen,plan,False)
            batch = dict(config=cpu,host="fixture",schedule=schedule,registration=analysis.digest(reg),
                         pool=analysis.sha(root/"pool/frozen.json"),meter=analysis.read(analysis.runner.METER),
                         supplement=None,builds={"core":{}})
            analysis.dump(folder/"batch.json",batch)
            analysis.dump(folder/"ready.json",{"batch.json":analysis.sha(folder/"batch.json")})
            j = schedule[0][0]
            analysis.dump(folder/"summary.json",[dict(job=j,kind="long",branch="not_reached",
                          entry_seconds=None,cpu=10,candidates=50,trace=[])])
            rec = dict(cpuset="2",sibling=3,busy={"3":0},job=j,batch_sha256=analysis.digest(batch),
                       raw=dict(files={},seconds=10,candidates=50),setup_cpu=1,setup_wall=1,improvements=[])
            analysis.dump(attempt/"run.json",rec)
            self.assertEqual(analysis.cpu_panel(root,reg,False)[2]["long_cpu"],10)
            analysis.dump(attempt/"run.json",dict(rec,cpuset="3"))
            with self.assertRaisesRegex(ValueError,"different cores"):
                analysis.cpu_panel(root,reg,False)

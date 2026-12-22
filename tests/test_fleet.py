"""Model-free scheduling, admission and isolation checks."""
from pathlib import Path
import tempfile
import time
from unittest.mock import patch
import unittest

from harness import fleet_policy as f, fleet_dispatch as pool, fleet_study as study
from harness import research as r, codex_quota


def usage(used, reset, second=None):
    item=dict(ordinaryUsageAllowed=True,primary=dict(windowDurationMins=10080,resetsAt=reset,usedPercent=used))
    if second is not None:
        item["secondary"]=dict(windowDurationMins=300,resetsAt=reset,usedPercent=second)
    return item


class Fleet(unittest.TestCase):
    def setUp(self):
        self.policy=f.settings()
        self.reset=int(time.time())+10000

    def test_account_and_reservation(self):
        x=usage(36,self.reset)
        w=f.windows(x)
        q=self.policy["quota"]
        self.assertTrue(f.capacity(x,w,q,22))
        self.assertFalse(f.capacity(usage(47,self.reset),w,q,22))
        self.assertFalse(f.capacity(usage(10,self.reset+1),w,q,2))
        self.assertFalse(f.capacity(usage(36,self.reset,69),w,q,0))
        both=usage(36,self.reset,70)
        self.assertFalse(f.capacity(both,f.windows(both),q,0))
        with tempfile.TemporaryDirectory() as tmp, patch.object(f,"snapshot",side_effect=TimeoutError):
            self.assertFalse(f.guard(Path(tmp),w,2))

    def test_worker_denies_changed_epoch_and_unknown_quota(self):
        settings=dict(fleet=self.policy,fleet_epoch=f.windows(usage(20,self.reset)),
                      fleet_minimum=4,subscription_stop_percent=70)
        with tempfile.TemporaryDirectory() as tmp:
            for when,used,expected in [(self.reset,64,True),(self.reset,65,False),(self.reset+1,5,False)]:
                sample=usage(used,when)
                v=dict(ordinaryUsageAllowed=True,rateLimitsByLimitId={"codex":sample})
                with patch.object(codex_quota,"_read",return_value=v):
                    self.assertEqual(codex_quota.record(Path(tmp),settings),expected)
                    v["rateLimitsByLimitId"]["other"]={}
                    self.assertFalse(codex_quota.record(Path(tmp),settings))

    def test_slots(self):
        nodes=self.policy["nodes"]
        self.assertEqual(nodes["athena"],["16-19","24-27","28-31"])
        self.assertEqual([f.ramp(self.policy,n) for n in (0,1,3,7)],[1,3,7,11])
        with self.assertRaises(ValueError):
            f.session(r.PRIVATE,"athena","20-23",["q"])
        self.assertNotIn("utux",nodes)

    def test_atomic_pair_placement(self):
        reg=dict(reverse=1,panels=dict(rounds=[dict(evaluation=["first","next"])]))
        hosts=[("athena","16-19"), ("mazu","20-23")]
        h=dict(placements={"first":list(hosts[1])},finished={"first-current":{}},errors={})
        pairs=list(pool.vacancies(reg,h,"heldout",{},hosts))
        self.assertEqual([(c,a,p) for c,_,a,p in pairs],
                         [("first","origin",hosts[1]),("next","origin",hosts[0])])
        self.assertEqual(len(list(pool.vacancies(reg,h,"heldout",{"first":{}},hosts))),1)
        self.assertEqual(len(list(pool.vacancies(reg,h,"heldout",{},hosts[:1]))),1)

    def test_scheduler_preserves_arms(self):
        order=[str(i) for i in range(15)]
        reg=dict(reverse=0,panels=dict(rounds=[dict(evaluation=order)]),fleet=self.policy,
                 epoch=f.windows(usage(36,self.reset)))
        h=dict(placements={},attempts={},finished={},errors={})
        seen=[]
        def invoke(root,reg,job,phase,reserved=None):
            if phase=="prepare":
                return True
            self.assertGreaterEqual(reserved,job["minimum"])
            seen.append(job)
            return dict(quota_ok=True,retry=0)
        def packet(root,reg,h,name,host,slot,arm,order,minimum):
            return dict(name=name,host=host,slot=slot,order=order,minimum=minimum),None
        def node(host):
            return dict(pin="pin",ready=self.policy["nodes"][host])
        reg["pin"]=dict(revision="pin")
        with (tempfile.TemporaryDirectory() as tmp, patch.object(study,"controller"),
              patch.object(study,"draw"),patch.object(study,"stage_packet"),patch.object(pool,"completed"),
              patch.object(study,"packet",side_effect=packet),patch.object(pool,"invoke",side_effect=invoke),
              patch.object(pool,"check_node",side_effect=node),patch.object(f,"guard",return_value=True)):
            import json
            (Path(tmp)/"admission.jsonl").write_text(json.dumps(dict(snapshot=usage(20,self.reset))))
            self.assertEqual(pool.dispatch(Path(tmp),reg,h,"heldout"),0)
        self.assertEqual(len(h["finished"]),30)
        for i,case in enumerate(order):
            legs=[j for j in seen if j["order"]==[case]]
            self.assertEqual([j["minimum"] for j in legs],[4,2])
            self.assertEqual([j["name"] for j in legs],[case+"-"+a+"-0" for a in f.pair_order(i,0)])
            self.assertEqual(len({(j["host"],j["slot"]) for j in legs}),1)

    def test_controller_cannot_draw_evaluation_before_review(self):
        with self.assertRaisesRegex(ValueError,"review"):
            study.draw(None,None,dict(reviews=[]),None,"heldout")

    def test_post_sample_and_helper_refusal(self):
        from harness import bridge
        from harness.common import dump
        batch=dict(fleet=self.policy,fleet_epoch=f.windows(usage(20,self.reset)),
                   fleet_minimum=4,subscription_stop_percent=70)
        response=dict(ordinaryUsageAllowed=True,rateLimitsByLimitId={"codex":usage(67,self.reset)})
        with tempfile.TemporaryDirectory() as tmp,patch.object(codex_quota,"_read",return_value=response):
            root=Path(tmp)
            dump(root/"batch.json",batch)
            self.assertTrue(codex_quota.record(root,batch,outstanding=0))
            response["rateLimitsByLimitId"]["codex"]=usage(70,self.reset)
            event=dict(child=False)
            bridge.delegate(root/"run",dict(role="inner",children=2),root/"unused",{"task":"test"},event)
            self.assertEqual(event["status"],"busy")
            self.assertEqual(len((root/"codex-quota.jsonl").read_text().splitlines()),2)

    def test_no_ambiguous_reissue(self):
        with self.assertRaisesRegex(ValueError,"recover interrupted"):
            pool.dispatch(Path("/unused"),dict(fleet=self.policy),dict(active={"q":{}}),"development")
        with self.assertRaisesRegex(ValueError,"finished"):
            pool.recover(None,None,dict(finished={"q-origin":{}}),
                         dict(key="q-origin",reviewer="test",reason="test"))

    def test_prepaid_helpers_consume_no_new_pair_reservation(self):
        from harness import bridge
        from harness.common import dump
        import json
        for minimum in (2,4):
            batch=dict(fleet=self.policy,fleet_epoch=f.windows(usage(20,self.reset)),
                       fleet_minimum=minimum,subscription_stop_percent=70)
            response=dict(ordinaryUsageAllowed=True,rateLimitsByLimitId={"codex":usage(67,self.reset)})
            with tempfile.TemporaryDirectory() as tmp,patch.object(codex_quota,"_read",return_value=response):
                root=Path(tmp)
                dump(root/"batch.json",batch)
                (root/"run").mkdir()
                with patch.object(bridge.multiprocessing,"get_context",side_effect=RuntimeError("before fork")):
                    with self.assertRaisesRegex(RuntimeError,"before fork"):
                        bridge.delegate(root/"run",dict(role="inner",children=2),root,{"task":"test"},dict(child=False))
                entry=json.loads((root/"codex-quota.jsonl").read_text())
                self.assertTrue(entry["allowed"])
                self.assertEqual(entry["reserved"],0)

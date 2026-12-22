import unittest
from harness import diagnostic_cpu as a, diagnosis as d


class Replay(unittest.TestCase):
    def setUp(self):
        self.plan = d.read(d.PLAN)
        self.graph = b"aag 4 2 0 2 2\n2\n4\n8\n0\n6 2 4\n8 6 4\n"
        self.spec = dict(inputs=2, outputs=2, depth=2)
        self.truth = b"1000\n0000"

    def test_conversion_and_high_output(self):
        for custom in (True, False):
            wire = a.convert(self.graph, self.spec, custom)
            result = a.recover(wire.decode(), self.spec, custom)
            self.assertEqual(result, self.graph)
            self.assertTrue(d.check_graph(result,self.truth,self.spec)["equivalent"])
            with self.assertRaises(ValueError):
                a.convert(self.graph.replace(b"\n0\n", b"\n1\n"), self.spec, custom)

    def test_cpu_censor_and_external_verifier(self):
        graph = b"aag 3 2 0 2 1\n2\n4\n6\n0\n6 4 2\n"
        self.assertEqual(a.fixture_truth(graph), self.truth)
        for custom, solver in ((True,"full_function"),(False,"core")):
            wire = a.convert(graph,self.spec,custom).decode()
            result = dict(seconds=2.1,events=[(2.05,wire)])
            ctr = dict(seconds=2,solver=solver)
            self.assertEqual(a.verify_curve(result,ctr,self.graph,self.spec,self.truth),[])
            result["events"] = [(1.25,wire)]
            row, = a.verify_curve(result,ctr,self.graph,self.spec,self.truth)
            self.assertEqual(row["ands"],1)
            with self.assertRaises(ValueError):
                a.verify_curve(result,ctr,self.graph,self.spec,b"0000\n0000")

    def test_paired_lanes(self):
        frozen = {"graphs":{k:[dict(file=k+str(i),structure=str(i)) for i in range(6)]
                            for k in self.plan["source_areas"]}}
        main = a.schedule(frozen,self.plan,False)
        self.assertEqual(main,a.schedule(frozen,self.plan,False))
        other = a.schedule(frozen,self.plan,True)
        self.assertEqual(sum(map(len,main)),360)
        self.assertEqual(sum(map(len,other)),120)
        for batch,extra in zip(main,other,strict=True):
            self.assertEqual({(x["graph"],x["seed"]) for x in batch},
                             {(x["graph"],x["seed"]) for x in extra})
            self.assertEqual([(x["graph"],x["seed"]) for x in batch if x["solver"]=="core"],
                             [(x["graph"],x["seed"]) for x in extra])
            self.assertEqual(len(batch),60)
            self.assertEqual(len(extra),20)
            self.assertEqual(len({(x["graph"],x["solver"],x["seed"]) for x in batch}),60)

    def test_no_uncharged_abc(self):
        from harness import diagnostic_guest
        from unittest.mock import patch
        from types import SimpleNamespace
        with patch.object(diagnostic_guest.time,"process_time",return_value=2), \
             patch.object(diagnostic_guest.resource,"getrusage",return_value=SimpleNamespace(ru_utime=4,ru_stime=3)):
            self.assertEqual(diagnostic_guest.cpu(),9)

    def test_restart_boundaries(self):
        cpu = self.plan["cpu"]
        def decision(*events):
            return a.branch_status([dict(seconds=t,ands=n) for t,n in events],cpu,d.read(a.METER))
        self.assertEqual(decision((1,45)),("not_reached",None))
        self.assertEqual(decision((1,41)),("skipped",1))
        self.assertEqual(decision((119.9,42)),("too_late",119.9))
        self.assertEqual(decision((2,42),(9,38)),("restart",2))

import unittest

from harness import diagnostic_analysis as analysis


class Analysis(unittest.TestCase):
    def test_deadline(self):
        curve = [(1,45),(11,41),(99,37)]
        self.assertEqual(analysis.crossing(curve,42),11)
        self.assertIsNone(analysis.crossing(curve,36))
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

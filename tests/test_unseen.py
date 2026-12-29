import hashlib
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import generate_unseen

# SHA-256 of the truth table used in the batch: one line per output, lowest first, inputs from the largest code down.
TRUTH = {
    "u01": "375902e7905e8ceb8c4a79e5cea85f912ec0139fd9c60b154f62423386024e2f",
    "u02": "28deada09e630969438b1807d95d40c926e25e90314e78cc0fad29c1647a25d2",
    "u03": "1faec9343c774a80ecec5571aa369486a43570a0b326c4d9f5c493f638855734",
    "u04": "e47061f0d0c430e8a2a645b75977a0c3e34c93449a4de601b43992249b2efe23",
    "u05": "5b5375326f649df8359eefad293c9a822ee1ee9ddea5d22a6c7ba6f1a711dd53",
    "u06": "32920f547770c16551a9b5e96961c05fe7cbfc74f3ced541abea25d5c4c2a582",
    "u07": "beaf7d4b8c54b5363f146289cfb1e7b6b42aaa359eb2a32151daf1a53218cc30",
    "u08": "1c49bbcce780051b5b04be8406775dfb66aadc0a3b680541ac7cbb8e23196f14",
    "u09": "0730e159c256cb93e5f1e6eb6b359197c0b4e7c0fc86971e6d1f3c4516f255f7",
    "u10": "3288ba2b2205e3735a5f3c4e625e18b195b811d44db1bd599ca2d068f2889664",
    "u11": "28825151ac9be71d6ba7825efadbeb2012bc90c07a30f81985d6265ff6076419",
    "u12": "30680b45695cba1191c57a5ef4f59e46586976120a6f648e30f607fbce3df11f",
    "u13": "b248e171ceea06569e1b0a0606fbe6571481418edc0d5a0f3b1bd3c2e6c85b4c",
    "u14": "fd861a856d25858fa73fc29207f7120abb3b7b630f1ffcc0cbc60db2672fb6d2",
    "u15": "4e016bbe9b7fcd2dfb02183863dea9ee5d0c75b219946959a38c30f06c999153",
    "u16": "fa4c4bfd30eb9e9aab4954aafb432c6ff2b7ca50aa90c625ee89a501f4cccd4d",
}


class Unseen(unittest.TestCase):
    def test_generator_writes_the_published_cases(self):
        with tempfile.TemporaryDirectory() as out:
            generate_unseen.main(out)
            for case in TRUTH:
                for name in ("case.json", "function.py"):
                    self.assertEqual((Path(out) / case / name).read_bytes(),
                                     (ROOT / "data/unseen" / case / name).read_bytes(), f"{case}/{name}")

    def test_functions_are_those_of_the_batch(self):
        for case, digest in TRUTH.items():
            folder = ROOT / "data/unseen" / case
            size = json.loads((folder / "case.json").read_text())
            spec = importlib.util.spec_from_file_location(case, folder / "function.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            values = [module.f(x) for x in reversed(range(1 << size["inputs"]))]
            lines = [bytes(48 + (y >> bit & 1) for y in values) for bit in range(size["outputs"])]
            self.assertEqual(hashlib.sha256(b"\n".join(lines)).hexdigest(), digest, case)


if __name__ == "__main__":
    unittest.main()

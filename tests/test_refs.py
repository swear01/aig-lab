import io
from pathlib import Path
import tarfile
import tempfile
import unittest

from harness import refs


class RefsTests(unittest.TestCase):
    def archive(self, points):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "vbs.tar.gz"
        with tarfile.open(path, "w:gz") as tar:
            for name, ands in points:
                data = f"aig {ands + 4} 4 0 1 {ands}\n".encode()
                info = tarfile.TarInfo(f"vbs/{name}.aig")
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        return path

    def test_smallest_area_within_limit(self):
        path = self.archive([("ex200_20", 50), ("ex200_10", 90), ("ex200_70", 30), ("ex201_12", 7)])
        points = refs.fronts(path)
        self.assertEqual(points["ex200"], [(10, 90), (20, 50), (70, 30)])
        self.assertEqual(refs.references(points, ["ex200", "ex201"], [64]),
                         {"ex200": {"64": 50}, "ex201": {"64": 7}})

    def test_missing_points_are_reported_not_filled(self):
        points = refs.fronts(self.archive([("ex200_70", 30)]))
        with self.assertRaisesRegex(ValueError, "ex200@64, ex202@64"):
            refs.references(points, ["ex200", "ex202"], [64])

    def test_bad_header(self):
        path = self.archive([])
        with tarfile.open(path, "w:gz") as tar:
            info = tarfile.TarInfo("ex200_3.aig")
            info.size = 4
            tar.addfile(info, io.BytesIO(b"aag\n"))
        with self.assertRaises(ValueError):
            refs.fronts(path)

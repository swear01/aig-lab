"""The extended development cases of issue #88 are the public functions they are named after."""

import csv
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

from harness.function_aig import compile_case

ROOT = Path(__file__).resolve().parents[1]
METHOD_A = json.loads((ROOT / "configs/baseline/relay/extended-1800.json").read_text())
METHOD_B = json.loads((ROOT / "configs/agentq/freehand-extended.json").read_text())
FIRST = json.loads((ROOT / "configs/agentq/freehand.json").read_text())


def digest(folder):
    """The SHA-256 of the truth table in the IWLS format: one line per output, highest input first."""
    spec = importlib.util.spec_from_file_location("case_function", folder / "function.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    case = json.loads((folder / "case.json").read_text())
    values = [module.f(x) for x in reversed(range(1 << case["inputs"]))]
    lines = ("".join("01"[value >> bit & 1] for value in values) for bit in range(case["outputs"]))
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


class ExtendedCases(unittest.TestCase):
    def test_both_methods_run_the_same_new_cases(self):
        self.assertEqual(METHOD_A["cases"], list(METHOD_B["cases"]))
        self.assertEqual(METHOD_A["seeds"], METHOD_B["seeds"])
        self.assertFalse(set(METHOD_B["cases"]) & set(FIRST["cases"]))
        self.assertEqual({k for k in FIRST if FIRST[k] != METHOD_B[k]}, {"purpose", "authorization", "cases", "search"})
        # The kit takes its search settings from the same file as method A.
        self.assertEqual(METHOD_B["search"], FIRST["search"] | dict(settings="configs/baseline/relay/extended-1800.json"))

    def test_public_cases_match_the_published_tables_and_no_case_repeats(self):
        with (ROOT / "data/iwls-widths.csv").open() as file:
            public = {row["sha256_lf_no_final_newline"]: row["example"]
                      for row in csv.DictReader(file) if row["edition"] == "2026"}
        digests = {name: digest(ROOT / folder) for name, folder in METHOD_B["cases"].items()}
        self.assertEqual(len(set(digests.values())), len(digests))
        for name, value in digests.items():
            self.assertEqual(public.get(value), name if name.startswith("ex") else None, name)

    def test_the_rotations_of_ex293_compile(self):
        folder = ROOT / METHOD_B["cases"]["ex293"]
        module = importlib.util.spec_from_file_location("case_function", folder / "function.py")
        function = importlib.util.module_from_spec(module)
        module.loader.exec_module(function)
        case = json.loads((folder / "case.json").read_text())
        values = [function.f(x) for x in reversed(range(1 << case["inputs"]))]
        truth = b"".join(bytes(48 + (value >> bit & 1) for value in values) + b"\n" for bit in range(case["outputs"]))
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "starts"
            compile_case(folder, truth, json.loads((ROOT / "configs/baseline/function.json").read_text()), out)
            self.assertTrue(list(out.glob("*.aig")))


if __name__ == "__main__":
    unittest.main()

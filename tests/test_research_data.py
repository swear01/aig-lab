"""Synthetic reviewed tasks. No provider, Docker or private archive required."""

import json
from pathlib import Path
import tempfile
import unittest

from bench.run import digest
from harness import preflight
from harness.common import dump, read
from harness.research_data import build_manifest, prepare, reserve, handoff


class ResearchDataTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.base = Path(work.name)
        self.root = self.base / "registered"
        self.manifest = self.base / "manifest.json"
        self.selection = dict(sampling="reviewed sample",
                              exposure=dict(cases=["reviewed"], families=["pub"], truths=[]),
                              cases=[dict(id="reviewed", family="pub", split="development", reference=0),
                                     dict(id="blind1", family="other", split="heldout", reference=1),
                                     dict(id="blind2", family="other", split="heldout", reference=1)])
        (self.base / "truth").mkdir()
        for c, formula, truth in zip(self.selection["cases"], ["x", "1 - x", "0"], ["10", "01\n", "00"]):
            key = c["id"]
            folder = self.base / "inputs/cases" / key
            folder.mkdir(parents=True)
            (folder / "task.txt").write_text("One bit in, one bit out")
            (folder / "function.py").write_text(f"def f(x): return {formula}")
            dump(folder / "case.json", dict(depth=3, inputs=1, outputs=1))
            (self.base / "truth" / f"{key}.truth").write_text(truth)
        dump(self.manifest, build_manifest(self.base, self.selection, 3))

    def test_fixed_preflight_partitions(self):
        registry = prepare(self.root, self.manifest, 3)
        self.assertEqual(registry["development"]["reviewed"]["exposure"], "known")
        self.assertEqual(len(registry["heldout"]), 2)
        for split, records in registry.items():
            folder = self.root / split
            cfg = dict(depth=3, environment={}, task_text={}, order=list(records))
            cases = preflight.freeze_cases(self.base / split, cfg, folder / "inputs",
                                           folder / "truth", read(folder / "references.json")["references"])
            self.assertEqual([r["id"] for r in cases], list(records))
            self.assertEqual({p.stem for p in (folder / "truth").iterdir()}, set(records))
        with self.assertRaises(ValueError):
            prepare(self.root, self.manifest, 3)

    def test_previously_seen_and_repeated_cases(self):
        for field, value in [("cases", "blind2"), ("families", "other"), ("truths", digest(b"01"))]:
            data = read(self.manifest)
            data["exposure"][field].append(value)
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "exposure"):
                build_manifest(self.base, data, 3)
        for change in [dict(family="PUB"), dict(id="../escape"), dict(reference=True), dict(id="blind2")]:
            data = read(self.manifest)
            data["cases"][1].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                build_manifest(self.base, data, 3)
        (self.base / "truth/blind2.truth").write_bytes(b"10\r\n")
        with self.assertRaisesRegex(ValueError, "duplicate normalized"):
            build_manifest(self.base, self.selection, 3)

    def test_public_task_cannot_include_host_paths(self):
        (self.base / "inputs/cases/blind2/task.txt").write_text("Read /var/tmp/hidden")
        with self.assertRaisesRegex(ValueError, "private marker"):
            prepare(self.root, self.manifest, 3)

    def test_stale_or_redirected_input_cannot_be_registered(self):
        target = self.base / "inputs/cases/blind1/function.py"
        target.write_text("def f(x): return x")
        with self.assertRaisesRegex(ValueError, "input changed"):
            prepare(self.root, self.manifest, 3)
        self.assertFalse((self.root / "development").exists())
        target.unlink()
        target.symlink_to(self.manifest)
        with self.assertRaises(ValueError):
            prepare(self.root, self.manifest, 3)

    def test_reservation_persists_after_unsealing_and_hides_names(self):
        heldout = prepare(self.root, self.manifest, 3)["heldout"]
        ledger = self.base / "registry.json"
        reserve(ledger, "first", heldout)
        reserve(ledger, "first", heldout)
        self.assertNotIn("other", ledger.read_text())
        for case, family, norm in (("blind1", "fresh", "a"), ("new", "other", "a"),
                                   ("new", "fresh", digest(b"01"))):
            with self.subTest(case=case), self.assertRaisesRegex(ValueError, "reserved"):
                reserve(ledger, "second", {case: dict(family=family, normalized=norm)})
        new = {"new": dict(family="fresh", normalized=digest(b"abc"))}
        with self.assertRaisesRegex(ValueError, "changed reservation"):
            reserve(ledger, "first", new)
        reserve(ledger, "second", new)
        self.assertEqual(len(read(ledger)), 2)

    def test_previous_development_can_only_be_reused_for_development(self):
        parts = prepare(self.root, self.manifest, 3)
        ledger = self.base / "registry.json"
        reserve(ledger, "first", parts["heldout"], parts["development"])
        with self.assertRaisesRegex(ValueError, "changed reservation"):
            reserve(ledger, "first", parts["heldout"])
        for case, family, norm in (("reviewed", "fresh", "a"), ("new", "Pub", "a"),
                                   ("new", "fresh", digest(b"10"))):
            with self.subTest(case=case), self.assertRaisesRegex(ValueError, "reserved"):
                reserve(ledger, "second", {case: dict(family=family, normalized=norm)})
        new = {"fresh": dict(family="new", normalized=digest(b"11"))}
        reserve(ledger, "second", new, parts["development"] | parts["heldout"])
        self.assertEqual(len(read(ledger)), 2)

    def test_stream_rejects_renamed_truth_and_reserved_family(self):
        parts = prepare(self.root, self.manifest, 3)
        ledger = self.base / "registry.json"
        with self.assertRaisesRegex(ValueError, "missing stream"):
            reserve(ledger, "empty", parts["heldout"], fresh=True)
        reserve(ledger, "pilot", parts["heldout"], parts["development"])
        held = {"unseen": dict(family="new", normalized=digest(b"11"))}
        for name, family, truth in [("newname", "pub", b"10"), ("REVIEWED", "otherdev", b"11xx"),
                                    ("rename", "other", b"unique")]:
            with self.assertRaisesRegex(ValueError, "reserved stream"):
                reserve(ledger, "stream", held, {name: dict(family=family, normalized=digest(truth))}, fresh=True)
        fresh = {"different": dict(family="pub", normalized=digest(b"unique"))}
        reserve(ledger, "stream", held, fresh, fresh=True)
        reserve(ledger, "stream", held, fresh, fresh=True)
        with self.assertRaisesRegex(ValueError, "reserved stream"):
            reserve(ledger, "late", {"unused": dict(family="later", normalized="a")}, held)

    def _archive(self):
        prepare(self.root, self.manifest, 3)
        inputs = self.root / "development/inputs"
        batch = self.base / "archive"
        label = "astra-reviewed-medium"
        run = batch / label
        (run / "task").mkdir(parents=True)
        for path in (inputs / "cases/reviewed").iterdir():
            (run / "task" / path.name).write_bytes(path.read_bytes())
        cases = (inputs / "cases.jsonl").read_bytes()
        (batch / "cases.jsonl").write_bytes(cases)
        dump(batch / "batch.json", dict(research=dict(split="development"), cases_sha256=digest(cases),
                                        order=["reviewed"], models={"astra": dict(effort="medium")}))
        dump(batch / "usage.json", [dict(label=label, case="reviewed", state="verified")])
        calls = []
        for i, program in enumerate(["print(41)", "print('/var/tmp/hidden')"]):
            call = run / f"call-{i}"
            call.mkdir()
            (call / "solver.py").write_text(program)
            calls.append(dict(id=call.name, tool="run_python", status="executed", end=3, feedback="secret",
                              artifacts={"solver.py": digest(program.encode())}))
        dump(run / "run.json", dict(batch_sha256=digest((batch / "batch.json").read_bytes()), start=1,
                                    case_name="reviewed", truth_sha256=json.loads(cases)["truth_sha256"],
                                    stop_class="auto", infrastructure_errors=[], calls=calls))
        return batch, run

    def test_handoff_is_a_positive_list(self):
        batch, run = self._archive()
        (run / "task/unreviewed").write_text("secret")
        (run / "workspace.tar.gz").write_text("secret")
        view = self.base / "view"
        proof = handoff(view, [batch])
        self.assertEqual(proof["example-0"]["case"], "reviewed")
        text = (view / "example-0/events.json").read_text()
        self.assertIn("print(41)", text)
        for marker in ("secret", "/var/tmp", "reviewed", "truth"):
            self.assertNotIn(marker, text)
        self.assertEqual(len(list((view / "example-0").iterdir())), 4)
        self.assertEqual(proof["example-0"]["files"]["events.json"], digest(text.encode()))

    def test_handoff_rejects_linked_task_or_crossed_archive(self):
        batch, run = self._archive()
        view = self.base / "view"
        path = run / "task/function.py"
        path.unlink()
        path.symlink_to(self.base / "inputs/cases/reviewed/function.py")
        with self.assertRaises(ValueError):
            handoff(view, [batch])
        dump(run / "run.json", read(run / "run.json") | {"case_name": "blind1"})
        with self.assertRaisesRegex(ValueError, "wrong development run"):
            handoff(view, [batch])
        self.assertFalse(view.exists())

    def test_handoff_rejects_holdout_missing_audit_and_forged_sources(self):
        batch, run = self._archive()
        view = self.base / "view"
        (run / "call-0/solver.py").write_text("print(42)")
        with self.assertRaisesRegex(ValueError, "changed call"):
            handoff(view, [batch])
        dump(batch / "usage.json", [])
        with self.assertRaisesRegex(ValueError, "incomplete"):
            handoff(view, [batch])
        dump(batch / "batch.json", {"research": {"split": "heldout"}})
        with self.assertRaisesRegex(ValueError, "not a development"):
            handoff(view, [batch])
        self.assertFalse(view.exists())

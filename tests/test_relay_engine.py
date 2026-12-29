import copy
from pathlib import Path
import subprocess
import tempfile
import unittest

from harness import relay_engine
from harness.common import ROOT, read
from harness.relay_logic import encode
from harness.relay_shallow import check

# Checks its arguments, then returns the start circuit it was given.
FAKE = """#!/bin/sh
echo "$@" >&2
mkdir -p "$2"
for last; do :; done
cp "$last" "$2/1.aig"
echo "1 1 1.aig"
"""


class EngineTest(unittest.TestCase):
    def setUp(self):
        self.cfg = read(ROOT / "configs/baseline/relay/screen-cpu.json")
        self.engine = self.cfg["engine"]
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def test_settings_are_checked(self):
        check(self.cfg)
        for change in (lambda c: c["engine"].update(commit="main"), lambda c: c["engine"].update(extra=1),
                       lambda c: c["engine"].pop("flags"), lambda c: c["engine"]["options"].update(epoch_ms=0),
                       lambda c: c["engine"]["search"].update(growth="2"), lambda c: c["engine"].update(search={}),
                       lambda c: c["engine"]["search"].update({"--out": 1}), lambda c: c.pop("engine"),
                       lambda c: c["engine"].update(options=[]), lambda c: c["engine"].update(search=[1]),
                       lambda c: c.update(engine=[]),
                       lambda c: c["shallow"].update(schedule=[["relay", 1]])):
            cfg = copy.deepcopy(self.cfg)
            change(cfg)
            with self.assertRaises((KeyError, ValueError)):
                check(cfg)

    def test_the_recommended_settings_never_run_abc(self):
        cfg = read(ROOT / "configs/baseline/relay/screen-engine.json")
        check(cfg)
        self.assertEqual(cfg["abc_workers"], 0)
        self.assertEqual({stage for stage, _ in cfg["shallow"]["schedule"]}, {"cpu"})

    def test_only_the_pinned_sources_are_fetched(self):
        origin = self.root / "origin"
        for name in ("src/aig/aig.cpp", "src/aig/include/aig.hpp", "src/refactor/include/factor.hpp",
                     "src/rwr/rwr.cpp", "src/search/main.cpp", "src/gpu/gpu.cpp", "top"):
            (origin / name).parent.mkdir(parents=True, exist_ok=True)
            (origin / name).write_text("old")
        git = ["git", "-C", str(origin), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        subprocess.run([*git, "init", "-q"], check=True)
        subprocess.run([*git, "config", "uploadpack.allowReachableSHA1InWant", "true"], check=True)
        subprocess.run([*git, "add", "."], check=True)
        subprocess.run([*git, "commit", "-qm", "1"], check=True)
        commit = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
        (origin / "src/aig/aig.cpp").write_text("new")
        subprocess.run([*git, "commit", "-qam", "2"], check=True)
        engine = self.engine | dict(repository=str(origin), commit=commit)
        sources = relay_engine.fetch(engine, self.root / "copy")
        self.assertEqual(sources, ["src/aig/aig.cpp", "src/rwr/rwr.cpp", "src/search/main.cpp"])
        self.assertTrue((self.root / "copy/src/refactor/include/factor.hpp").exists())
        self.assertEqual((self.root / "copy/src/aig/aig.cpp").read_text(), "old")
        self.assertFalse((self.root / "copy/src/gpu").exists())
        command = relay_engine.command(engine, sources, "/build/src", "/build/x")
        self.assertIn("/build/src/src/search/main.cpp", command)
        self.assertIn("-I/build/src/src/refactor/include", command)
        self.assertEqual(command[-2:], ["-o", "/build/x"])

    def test_every_source_folder_of_a_later_commit_is_fetched(self):
        origin = self.root / "origin"
        for name in ("src/aig/aig.cpp", "src/refactor/include/factor.hpp", "src/rwr/rwr.cpp", "src/search/main.cpp",
                     "src/cpu/mapper.cpp", "src/cpu/include/cpu/mapper.hpp", "src/gpu/gpu.cpp"):
            (origin / name).parent.mkdir(parents=True, exist_ok=True)
            (origin / name).write_text("new")
        git = ["git", "-C", str(origin), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        subprocess.run([*git, "init", "-q"], check=True)
        subprocess.run([*git, "add", "."], check=True)
        subprocess.run([*git, "commit", "-qm", "1"], check=True)
        commit = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
        sources = relay_engine.fetch(self.engine | dict(repository=str(origin), commit=commit), self.root / "copy")
        self.assertIn("src/cpu/mapper.cpp", sources)
        self.assertFalse((self.root / "copy/src/gpu").exists())
        self.assertIn("-I/s/src/cpu/include", relay_engine.command(self.engine, sources, "/s", "/x"))

    def test_every_setting_reaches_the_engine(self):
        binary = self.root / "engine"
        binary.write_text(FAKE)
        binary.chmod(0o755)
        start = self.root / "start.aig"
        start.write_bytes(encode([1, 2], [6], {3: (2, 4)})[0])
        front, log = relay_engine.search(binary, self.root / "out", self.engine, 4, 7, 64, [start], 12.5, 60)
        self.assertEqual(front, [(start.read_bytes(), 1, 1)])
        self.assertIn("--cpu 12.5 --wall 60 --threads 4 --seed 7 --max-depth 64", log[0])
        for name, value in self.engine["search"].items():
            self.assertIn(f"--set {name}={value}", log[0])


if __name__ == "__main__":
    unittest.main()

import copy
import json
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
set -eu
echo "$@" >&2
test "$1 $2" = "run search"
while test "$1" != "--out"; do shift; done
mkdir -p "$2"
for last; do :; done
cp "$last" "$2/d1.aig"
echo '{"status":"ok","results":[{"depth":1,"ands":1,"file":"d1.aig","verified":true}]}' > "$2/summary.json"
echo "$2/summary.json"
"""


class EngineTest(unittest.TestCase):
    def setUp(self):
        self.cfg = read(ROOT / "configs/baseline/relay/screen-engine.json")
        self.engine = self.cfg["engine"]
        self.engine["options"]["memory_mib"] = 4096
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def test_settings_are_checked(self):
        check(self.cfg)
        for change in (lambda c: c["engine"].update(commit="main"), lambda c: c["engine"].update(extra=1),
                       lambda c: c["engine"].pop("flags"), lambda c: c["engine"]["options"].update(epoch_ms=0),
                       lambda c: c["engine"]["search"].update(growth="2"), lambda c: c["engine"].update(search={}),
                       lambda c: c["engine"]["options"].update(memory_mib=0),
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

    def test_pinned_cpu_build(self):
        origin = self.root / "origin"
        paths = ("CMakeLists.txt", "cmake/tool.cmake", "src/aig/aig.cpp", "src/flow/main.cpp",
                 "src/search/search.cpp", "src/run/include/run/commands.hpp", "src/cpu/mapper.cpp")
        for name in (*paths, "src/gpu/gpu.cpp", "unrelated"):
            (origin / name).parent.mkdir(parents=True, exist_ok=True)
            (origin / name).write_text("old")
        git = ["git", "-C", str(origin), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        subprocess.run([*git, "init", "-q"], check=True)
        subprocess.run([*git, "add", "."], check=True)
        subprocess.run([*git, "commit", "-qm", "1"], check=True)
        commit = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
        (origin / "src/aig/aig.cpp").write_text("new")
        subprocess.run([*git, "commit", "-qam", "2"], check=True)
        relay_engine.fetch(self.engine | dict(repository=str(origin), commit=commit), self.root / "copy")
        for path in paths:
            self.assertEqual((self.root / "copy" / path).read_text(), "old")
        self.assertFalse((self.root / "copy/src/gpu").exists())
        configure, build = relay_engine.commands(self.engine, "/build", 4)
        self.assertIn("-DAIG_CPU_ONLY=ON", configure)
        self.assertIn("-DBUILD_TESTING=OFF", configure)
        self.assertIn("aig", build)

    def test_no_unverified_or_misreported_result(self):
        binary = self.root / "engine"
        start = self.root / "start.aig"
        start.write_bytes(encode([1, 2], [6], {3: (2, 4)})[0])
        for key, value in [("verified", False), ("ands", 0), ("depth", 0), ("file", "../start.aig")]:
            with self.subTest(key=key):
                original = dict(depth=1, ands=1, file="d1.aig", verified=True)
                bad = json.dumps(original | {key: value})
                binary.write_text(FAKE.replace(json.dumps(original, separators=(",", ":")), bad))
                binary.chmod(0o755)
                with self.assertRaises(ValueError):
                    relay_engine.search(binary, self.root / key, self.engine, 4, 7, 64, [start], 12.5, 60)

    def test_every_setting_reaches_the_engine(self):
        binary = self.root / "engine"
        binary.write_text(FAKE)
        binary.chmod(0o755)
        start = self.root / "start.aig"
        start.write_bytes(encode([1, 2], [6], {3: (2, 4)})[0])
        front, log = relay_engine.search(binary, self.root / "out", self.engine, 4, 7, 64, [start], 12.5, 60)
        self.assertEqual(front, [(start.read_bytes(), 1, 1)])
        self.assertIn("run search", log[0])
        self.assertIn("--cpu-seconds 12.5 --seconds 60 --threads 4 --seed 7 --max-depth 64", log[0])
        self.assertIn("--memory-mib 4096", log[0])
        self.assertIn("--no-sandbox", log[0])
        for name, value in self.engine["search"].items():
            self.assertIn(f"--set {name}={value}", log[0])


if __name__ == "__main__":
    unittest.main()

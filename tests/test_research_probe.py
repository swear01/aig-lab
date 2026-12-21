"""Opt in to live CPU-only checks with AIG_RESEARCH_TEST_CPU set to one free test CPU."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from bench import resources
from harness import research_probe, research_snapshot
from harness.common import ROOT, read


class ResearchProbe(unittest.TestCase):
    def test_admit_only_neutral_document_mount(self):
        host = dict(NetworkMode="none", ReadonlyRootfs=True, Tmpfs={"/work": "", "/task": "", "/tmp": ""})
        document = Path("/fixture/resources.txt")
        bind = dict(Type="bind", Source=str(document), Destination="/opt/eda/README.txt", RW=False)
        info = dict(HostConfig=host, Mounts=[bind])
        research_probe._isolation(info, document)
        for mounts in ([], [dict(bind, RW=True)], [dict(bind, Source="/home")],
                       [bind, dict(bind, Destination="/extra")], [bind, dict(bind, Type="tmpfs")]):
            with self.assertRaises(ValueError):
                research_probe._isolation(dict(info, Mounts=mounts), document)
        for change in (dict(NetworkMode="bridge"), dict(ReadonlyRootfs=False), dict(Tmpfs={})):
            with self.assertRaises(ValueError):
                research_probe._isolation(dict(info, HostConfig=dict(host, **change)), document)

    @unittest.skipUnless(os.getenv("AIG_RESEARCH_TEST_CPU"), "requires the local pinned image and a test CPU")
    def test_live_discovery_reset_and_rebuild(self):
        cpu = os.environ["AIG_RESEARCH_TEST_CPU"]
        self.assertIn(int(cpu), os.sched_getaffinity(0))
        config = ROOT / "configs/research"
        plan = read(config / "plan.json")
        definition = read(ROOT / plan["base_image"])
        image = next(i for i in definition["daemon_ids"] if not subprocess.run(
            ["docker", "image", "inspect", i], capture_output=True, check=False).returncode)
        policy, base = plan["workspace"], definition["config_digest"]
        path = "configs/resources/smoke.json"
        profile, _ = resources.load(ROOT / path)
        with tempfile.TemporaryDirectory(dir="/var/tmp/aig-lab", prefix="probe-test-") as tmp:
            root = Path(tmp)
            store = root / "store"
            snap = research_snapshot.freeze(config / "start", store, base, policy)
            batch = dict(identity=dict(daemon_id=image), resources=path, cpusets=[cpu],
                         preflight_seconds=read(config / "batch.json")["preflight_seconds"],
                         research=dict(store=str(store), snapshot=snap, fixed="fixture", base=base, policy=policy))
            result = research_probe.check(root, batch, profile)
            self.assertEqual(result["snapshot"], snap)
            self.assertTrue(all(result[k] for k in ("discovery", "isolation", "reset", "rebuild")))

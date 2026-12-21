import copy
import json
from pathlib import Path
import unittest

from bench import resources

ROOT = Path(__file__).resolve().parents[1]
PROFILES = sorted((ROOT / "configs/resources").glob("*.json"))


class ProfileTests(unittest.TestCase):
    def test_every_checked_in_profile_is_valid(self):
        self.assertTrue(PROFILES)
        for path in PROFILES:
            with self.subTest(path=path.name):
                resources.load(path)

    def test_experiment_profiles_match_the_environment_draft(self):
        # docs/environment.md: 4 dedicated CPU cores and 16 GiB per run.
        for name in ("e0-cpu.json", "e0-gpu.json"):
            profile, _ = resources.load(ROOT / "configs/resources" / name)
            self.assertEqual(profile["cpus"], 4)
            self.assertEqual(profile["memory_mib"], 16 * 1024)
            self.assertGreaterEqual(profile["pids"], 1024)
        self.assertEqual(resources.load(ROOT / "configs/resources/e0-gpu.json")[0]["gpus"], ["0"])

    def test_docker_args_follow_the_profile(self):
        profile, _ = resources.load(ROOT / "configs/resources/e0-gpu.json")
        args = resources.docker_args(profile, "16-19")
        pairs = dict(zip(args[::2], args[1::2]))
        self.assertEqual(pairs["--cpus"], "4")
        self.assertEqual(pairs["--memory"], "16384m")
        self.assertEqual(pairs["--memory-swap"], "16384m")
        self.assertEqual(pairs["--pids-limit"], "4096")
        self.assertEqual(pairs["--cpuset-cpus"], "16-19")
        self.assertEqual(pairs["--gpus"], '"device=0"')
        self.assertNotIn("--gpus", resources.docker_args(resources.load(ROOT / "configs/resources/e0-cpu.json")[0]))

    def test_docker_and_systemd_disable_swap(self):
        for path in PROFILES:
            with self.subTest(path=path.name):
                profile, _ = resources.load(path)
                args = resources.docker_args(profile)
                pairs = dict(zip(args[::2], args[1::2], strict=True))
                self.assertEqual(pairs["--memory"], f"{profile['memory_mib']}m")
                self.assertEqual(pairs["--memory-swap"], pairs["--memory"])
                self.assertEqual(args.count("--annotation"), 1)
                self.assertEqual(pairs["--annotation"], "org.systemd.property.MemorySwapMax=uint64 0")

    def test_invalid_profiles_are_rejected(self):
        base = json.loads((ROOT / "configs/resources/e0-cpu.json").read_text())
        broken = {
            "missing key": lambda p: p.pop("pids"),
            "extra key": lambda p: p.update(network="bridge"),
            "zero cpus": lambda p: p.update(cpus=0),
            "string memory": lambda p: p.update(memory_mib="16g"),
            "tmpfs exceeds memory": lambda p: p["tmpfs_mib"].update(work=20000),
            "bad gpu": lambda p: p.update(gpus=[0]),
        }
        for name, mutate in broken.items():
            with self.subTest(name=name):
                profile = copy.deepcopy(base)
                mutate(profile)
                with self.assertRaises(ValueError):
                    resources.validate(profile)
        with self.assertRaises(ValueError):
            resources.docker_args(base, "0-3; rm -rf /")


if __name__ == "__main__":
    unittest.main()

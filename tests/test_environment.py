"""Per-version environment files reproduce the text that used to be hard-coded (commit 1f0b585)."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from bench import run
from harness import adapters, bridge, driver
from harness.common import ROOT, load_config, read

OLD_PI = {
    "run_python": "Execute Python in this task's offline /work directory. Files persist. Returns stdout and stderr.",
    "submit": "Run Python that prints a single AAG to stdout. Get the host verdict, AND count, depth or counterexample.",
}
OLD_CLAUDE = {
    "run_python": "Run Python in the offline /work directory. Files persist. Returns stdout and stderr.",
    "submit": "Run Python in /work. Print one ASCII AIGER on stdout for independent checking. Returns equivalence, AND count, depth or counterexample.",
}
E0 = read(ROOT / "configs/versions/e0/environment.json")


def old_prompt(batch, task):
    seconds = batch["duration"]
    children = batch["children"]
    delegation = ""
    if children:
        delegation = "You may ask one helper via task"
        if children == 2:
            delegation += " or two in parallel via task and task2"
        elif children > 2:
            delegation += f" or up to {children} in parallel via task through task{children}"
        delegation = ("Use delegate only if useful. " + delegation +
                      ". Helpers share the same model, workspace and deadline. Use distinct file names.\n")
    public = "\n".join(n + ":\n" + (task / n).read_text() for n in run.PUBLIC_FILES)
    return f"""Synthesize the following combinational AIG. The wall-clock ceiling is {seconds} seconds, including reasoning, tools and verification. You decide when to finish. You may keep optimizing after a valid submission or end immediately when further work seems unlikely to help. There is no minimum runtime or required number of attempts. To stop, send your final short answer including the reason for stopping. You may also stop without a solution and explain why.
Use the provided tools. run_python executes Python 3 with standard library in a persistent, isolated /work directory. You can write, edit or replace any tools there. Import the public function with 'from function import f'. The three public files are in /task. Each call starts a new Python process. Files persist.
submit executes Python there and verifies the single ASCII (AAG) or binary (AIG) AIGER circuit printed to stdout. For binary use sys.stdout.buffer.write. Only graphs sent through submit count. Diagnostics belong on stderr. The verifier checks every input, returns counterexamples, and preserves the smallest passing graph. You may resubmit.
ASCII AIGER header: aag M I 0 O A. M is the largest variable index (I+A for dense IDs), I inputs, O outputs, A ANDs. Follow with I input literals, O output literals, and A triples (lhs rhs rhs), one per line. Input literals start at 2. Inversion toggles bit 0. Maximum 100000 ANDs, 8 MiB.
{batch["tool_info"]}
{delegation}""" + public


def old_delegate(slots):
    description = "Delegate task to one same-model helper. "
    if slots == 2:
        description += "Supply task2 to run two helpers in parallel. "
    elif slots > 2:
        description += f"Supply task2 through task{slots} to run helpers in parallel. "
    return description + "Shared time and work directory, no nested delegation."


def old_helper(out, tool_info, index, remaining):
    prompt = (
        "You are a same-model helper. Complete only the subtask below and stop when "
        "you judge it complete. No further delegation. Share /work with your team. "
        f"Use distinct filenames for helper {index + 1}. A submission is optional. "
        f"Remaining time: {remaining:.1f}s.\n"
        "run_python executes Python 3 in /work. Files persist. Import f from function. "
        "submit runs Python that prints an ASCII AIGER circuit on stdout and returns "
        "the host verdict. Use stderr for diagnostics.\n"
    )
    prompt += tool_info + "\n"
    prompt += "\n".join((out / "task" / name).read_text() for name in run.PUBLIC_FILES)
    return prompt


class ByteIdentityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name)
        (self.out / "task").mkdir()
        for name in run.PUBLIC_FILES:
            (self.out / "task" / name).write_text(f"{{goal}} {{public}} {{0}} {name}\n")

    def test_prompt(self):
        batch, _ = load_config(ROOT / "configs/batches/e0-dev.json")
        for children in range(4):
            with self.subTest(children=children):
                batch.update(children=children, duration=777)
                self.assertEqual(driver.prompt_for(batch, self.out / "task"),
                                 old_prompt(dict(batch, tool_info=E0["tool_info"]), self.out / "task"))

    def test_tools_and_delegate(self):
        for children in range(4):
            for child in (False, True):
                for adapter, old in (("pi", OLD_PI), ("claude", OLD_CLAUDE)):
                    cfg = dict(children=children, model=dict(adapter=adapter), environment=E0)
                    env = adapters.tools_env(cfg, self.out, child)
                    self.assertEqual(env["AIG_DELEGATE"], old_delegate(0 if child else children))
                    self.assertEqual(json.loads(env["AIG_TOOLS"]), old)
        for name in ("pi.ts", "mcp.py"):
            self.assertNotIn("offline /work directory", (ROOT / "harness" / name).read_text())

    def test_helper(self):
        cfg = dict(deadline=0, environment=E0)
        with patch.object(run, "remaining", return_value=12.345):
            for index in range(3):
                self.assertEqual(bridge.helper_prompt(self.out, cfg, "do {task}", index),
                                 old_helper(self.out, E0["tool_info"], index, 12.345) + "\nSubtask:\ndo {task}")


class LoadConfigTests(unittest.TestCase):
    config = ROOT / "configs/batches/e0-dev.json"

    def load(self, raw=None, **files):
        def fake(path):
            if path == self.config:
                return raw
            return files.get(path.name if path.name != "environment.json" else "environment", read(path))

        with patch("harness.common.read", side_effect=fake):
            return load_config(self.config)

    def test_versions_and_task(self):
        raw = read(self.config)
        cfg, _ = load_config(self.config)
        self.assertEqual((cfg["version"], cfg["environment"], cfg["image"]["daemon_ids"] != []), ("e0", E0, True))
        for change in ({"version": None}, {"version": "e999"}, {"version": "x1"}, {"version": "../e0"},
                       {"task": "configs/other.json"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.load(dict(raw, **change))
        with self.assertRaises(ValueError):
            self.load({k: v for k, v in raw.items() if k != "version"})
        with self.assertRaises(ValueError):
            self.load(dict(raw, tool_info="x"))

    def test_prompt_placeholders(self):
        raw = read(self.config)
        for bad in (E0["prompt"].replace("{public}", ""), E0["prompt"] + "{public}",
                    E0["prompt"].replace("{goal}", "")):
            with self.subTest(prompt=bad[-20:]), self.assertRaisesRegex(ValueError, "placeholder"):
                self.load(raw, environment=dict(E0, prompt=bad))
        with self.assertRaises(ValueError):
            self.load(raw, environment={k: v for k, v in E0.items() if k != "helper_prompt"})

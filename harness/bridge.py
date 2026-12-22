"""Host-side dispatch for the only tools made available to the model."""

from contextlib import ExitStack, suppress
import fcntl
import json
import multiprocessing
from multiprocessing.connection import wait
import os
import signal
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bench import loop, run
from harness import flash_compute
from harness.adapters import harness
from harness.common import dump, fill, read


def helper_prompt(out, cfg, task, index):
    public = "" if cfg.get("role") == "outer" else "\n".join(
        (out / "task" / name).read_text() for name in run.PUBLIC_FILES)
    return fill(cfg["environment"]["helper_prompt"], {
        "number": str(index + 1), "remaining": f"{run.remaining(cfg['deadline']):.1f}",
        "tool_info": cfg["environment"]["tool_info"], "public": public, "task": task})


def helper(out, cfg, folder, task, index):
    # Keep the root session, but give this worker and its client a common kill target.
    os.setpgrp()
    deadline = cfg["deadline"]
    prompt = helper_prompt(out, cfg, task, index)
    report = harness(out, prompt, deadline, child=True)
    if report.get("failure"):
        raise RuntimeError("helper failed")
    dump(folder / f"helper-{index}.json", {"answer": report.get("text", "")[:8000]})


def reap_helper(proc):
    proc.join()
    # The client can still be running if its worker was killed mid-call.
    with suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)


def delegate(out, cfg, folder, args, event):
    if event["child"] or not 0 < len(args) <= cfg["children"]:
        raise ValueError("invalid delegation")
    keys = ["task" if i == 1 else f"task{i}" for i in range(1, len(args) + 1)]
    if set(args) != set(keys) or not all(isinstance(t, str) and t.strip() for t in args.values()):
        raise ValueError("expected consecutive nonempty tasks")
    if cfg.get("role") and (out.parent/"batch.json").exists():
        batch = read(out.parent/"batch.json")
        if "fleet" in batch:
            from harness import codex_quota
            # Helpers share the already reserved parent budget, regardless of arm order.
            if not codex_quota.record(out.parent,batch,outstanding=0):
                event["status"]="busy"
                return {"error":"Helper admission unavailable."}
    with ExitStack() as slots:
        reserved = []
        for i in range(cfg["children"]):
            lock = slots.enter_context((out / f"child-{i}.lock").open("a"))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            reserved.append(i)
            if len(reserved) == len(args):
                break
        if len(reserved) != len(args):
            event["status"] = "busy"
            return {"error": "Not enough free helper slots."}
        event["slots"] = reserved
        context = multiprocessing.get_context("fork")
        workers = [context.Process(target=helper, args=(out, cfg, folder, args[k], i))
                   for k, i in zip(keys, reserved)]
        pending = {}
        try:
            for proc in workers:
                proc.start()
                pending[proc.sentinel] = proc
            while pending:
                ready = wait(pending, timeout=run.remaining(cfg["deadline"]))
                if not ready:
                    raise TimeoutError()
                for handle in ready:
                    proc = pending.pop(handle)
                    reap_helper(proc)
                    if proc.exitcode != 0:
                        raise RuntimeError("helper failed")
        finally:
            for proc in pending.values():
                # Also cover a worker that has not reached setpgrp() yet.
                if proc.is_alive():
                    proc.kill()
                reap_helper(proc)
        answers = {}
        for n, i in enumerate(reserved, 1):
            key = "answer" if n == 1 else f"answer{n}"
            answers[key] = read(folder / f"helper-{i}.json")["answer"]
        event["status"] = "returned" if any(answers.values()) else "empty"
        return answers


def oom_kills(docker, name, deadline):
    """The container's cumulative cgroup oom_kill count. Docker's OOMKilled flag stays set after the first kill."""
    result = run.checked([*docker, "exec", name, "cat", "/sys/fs/cgroup/memory.events"], run.remaining(deadline))
    return int(dict(row.split() for row in result.stdout.decode().splitlines())["oom_kill"])


def killed_for_memory(docker, name, deadline, before, event):
    """Whether oom_kill rose since `before`. Leftover processes can hold the cgroup full, so a failed read
    after a killed call is recorded on the call and does not turn a model result into an infrastructure error."""
    try:
        return oom_kills(docker, name, deadline) > before
    except RuntimeError:
        event["oom_kill_unreadable"] = True
        return False


def byte_hint(stderr):
    """Diagnose the interpreter's actual failure without rewriting solver code or values."""
    last = stderr.rstrip().split("\n")[-1]
    if last not in ("ValueError: byte must be in range(0, 256)", "ValueError: bytes must be in range(0, 256)"):
        return None
    frames = re.findall(r'File "[^"\n]+", line (\d+)', stderr)
    where = f" at traceback line {frames[-1]}" if frames else ""
    return (f"Byte outside 0..255{where}. Check each integer before writing it. "
            "For binary AIGER encode nonnegative deltas in 7-bit groups with a continuation bit. "
            "Do not truncate the value. For ASCII write decimal digits.")


def execute(cfg, folder, event):
    docker, name, deadline = cfg["docker"], cfg["name"], cfg["deadline"]
    feedback = {}
    # A call is memory-killed only if the count rose during it and it died by SIGKILL.
    kills = oom_kills(docker, name, deadline)
    if event["tool"] == "submit":
        truth = run.read_file(Path(cfg["truth"]), run.MAX_TRUTH)
        event["status"] = loop.submit(docker, name, folder, cfg["case"], truth, deadline, event)
        event["artifacts"]["candidate.aiger"] = run.digest((folder / "candidate.aiger").read_bytes())
        if event.get("verdict"):
            feedback["verdict"] = event["verdict"]
        if event.get("trimmed_lines"):
            feedback["normalization"] = (f"Removed {event['trimmed_lines']} extra blank line(s) from line "
                                         f"{event['first_trimmed_line']}. Write exactly one final newline.")
        err = (folder / "solver.stderr").read_bytes()
        if event.get("exit_code") in (137, -9) and killed_for_memory(docker, name, deadline, kills, event):
            event["memory_exhausted"] = True
    else:
        boot = "import sys\nprint('solver started', file=sys.stderr, flush=True)\n"
        if cfg.get("role") == "outer":
            boot += "sys.path.insert(0, '/work')\nexec(compile(sys.stdin.buffer.read(), 'solver.py', 'exec'))"
            source = (folder / "solver.py").read_bytes()
        else:
            boot += run.SOLVER_BOOT
            source = run.solver_input(folder)
        cmd = [*docker, "exec", "-i", name, "python3", "-I", "-B", "-c", boot]
        with (folder / "stdout").open("wb") as stdout, (folder / "stderr").open("wb") as stderr:
            proc = subprocess.run(cmd, input=source, stdout=stdout, stderr=stderr,
                                  preexec_fn=run.limit_output, timeout=run.remaining(deadline))
        err = (folder / "stderr").read_bytes()
        if proc.returncode:
            state = run.container_state(docker, name, deadline)
            # A solver killed for memory is a model result, also in the smoke; a dead container is not.
            if state["Error"] or not state["Running"]:
                raise RuntimeError("container failed")
            if proc.returncode in (137, -9) and killed_for_memory(docker, name, deadline, kills, event):
                event["memory_exhausted"] = True
        stdout = (folder / "stdout").read_bytes()
        feedback.update(stdout=stdout[:10000].decode(errors="replace"),
                        exit_code=proc.returncode)
        event["status"] = "executed" if proc.returncode == 0 else "solver_failed"
    marker = b"solver started\n"
    if not err.startswith(marker):
        raise RuntimeError("Docker exec failed")
    # A successful wrapper may echo a failed subprocess diagnostic to stdout.
    diagnostics = [err]
    if event["tool"] == "run_python":
        diagnostics.append(stdout)
    failures = (b"Resource temporarily unavailable", b"No space left on device", b"Cannot fork")
    if any(token in data for data in diagnostics for token in failures):
        raise RuntimeError("resource failure in solver")
    # Memory exhaustion is a model result (protocol), in the smoke as well.
    if any(token in data for data in diagnostics for token in (b"Cannot allocate memory", b"MemoryError")):
        event["memory_exhausted"] = True
    feedback["stderr"] = err[len(marker):][-3000:].decode(errors="replace")
    if event["status"] == "solver_failed":
        hint = byte_hint(feedback["stderr"])
        if hint:
            feedback["hint"] = hint
    return feedback


def dispatch(out, cfg, payload, child):
    deadline = cfg["deadline"]
    folder = Path(tempfile.mkdtemp(prefix=f"call-{time.monotonic_ns()}-", dir=out))
    tool = payload["name"]
    event = dict(id=folder.name, tool=tool, child=child, artifacts={}, start=time.time())
    dump(folder / "started.json", event)
    feedback = {}
    try:
        run.remaining(deadline)
        if (out / "infra_error").exists():
            raise RuntimeError("run halted after infrastructure error")
        if cfg.get("role") == "outer" and tool == "submit":
            raise ValueError("outer research has no submission tool")
        if tool == "delegate":
            feedback = delegate(out, cfg, folder, payload["arguments"], event)
        elif tool in ("submit", "run_python"):
            code = payload["arguments"]["code"].encode()
            if len(code) > run.MAX_SOURCE:
                raise ValueError("source too large")
            if cfg.get("role") != "outer":
                (folder / "task").symlink_to("../task")
            run.save(folder, "solver.py", code, event)
            with (out / "exec.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                with flash_compute.tool(cfg):
                    feedback = execute(cfg, folder, event)
        else:
            raise ValueError("unknown tool")
        run.remaining(deadline)
    except (subprocess.TimeoutExpired, TimeoutError):
        event["status"] = "timeout"
    except ValueError as error:
        event.update(status="tool_error", detail=str(error))
    except Exception as error:
        event.update(status="infrastructure_error", detail=repr(error)[:500])
    event["end"] = time.time()
    feedback.update(status=event["status"], remaining_seconds=round(max(0, deadline - time.monotonic()), 1))
    event["feedback"] = feedback
    dump(folder / "result.json", event)
    if event["status"] == "infrastructure_error":
        with (out / "infra_error").open("a") as log:
            print(folder.name, event["detail"], file=log)
    return feedback


if __name__ == "__main__":
    root = Path(os.environ["AIG_OUT"])
    print(json.dumps(dispatch(root, read(root / "config.json"), json.load(sys.stdin),
                              os.environ["AIG_CHILD"] == "1")))

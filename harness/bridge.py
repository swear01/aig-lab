"""Host-side dispatch for the only tools made available to the model."""

from contextlib import ExitStack, suppress
import fcntl
import json
import multiprocessing
from multiprocessing.connection import wait
import os
import signal
from pathlib import Path
import subprocess
import sys
import tempfile
import time

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bench import loop, run
from harness.adapters import harness
from harness.common import dump, read


def helper(out, cfg, folder, task, index):
    # Keep the root session, but give this worker and its client a common kill target.
    os.setpgrp()
    deadline = cfg["deadline"]
    prompt = (
        "You are a same-model helper. Complete only the subtask below and stop when "
        "you judge it complete. No further delegation. Share /work with your team. "
        f"Use distinct filenames for helper {index + 1}. A submission is optional. "
        f"Remaining time: {run.remaining(deadline):.1f}s.\n"
        "run_python executes Python 3 in /work. Files persist. Import f from function. "
        "submit runs Python that prints an ASCII AIGER circuit on stdout and returns "
        "the host verdict. Use stderr for diagnostics.\n"
    )
    prompt += cfg["tool_info"] + "\n"
    prompt += "\n".join((out / "task" / name).read_text() for name in run.PUBLIC_FILES)
    prompt += "\nSubtask:\n" + task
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


def execute(cfg, folder, event):
    docker, name, deadline = cfg["docker"], cfg["name"], cfg["deadline"]
    feedback = {}
    if event["tool"] == "submit":
        truth = run.read_file(Path(cfg["truth"]), run.MAX_TRUTH)
        event["status"] = loop.submit(docker, name, folder, cfg["case"], truth, deadline, event)
        event["artifacts"]["candidate.aiger"] = run.digest((folder / "candidate.aiger").read_bytes())
        if event.get("verdict"):
            feedback["verdict"] = event["verdict"]
        err = (folder / "solver.stderr").read_bytes()
    else:
        boot = "import sys\nprint('solver started', file=sys.stderr, flush=True)\n" + run.SOLVER_BOOT
        cmd = [*docker, "exec", "-i", name, "python3", "-I", "-B", "-c", boot]
        with (folder / "stdout").open("wb") as stdout, (folder / "stderr").open("wb") as stderr:
            proc = subprocess.run(cmd, input=run.solver_input(folder), stdout=stdout, stderr=stderr,
                                  preexec_fn=run.limit_output, timeout=run.remaining(deadline))
        err = (folder / "stderr").read_bytes()
        if proc.returncode:
            state = run.container_state(docker, name, deadline)
            # A solver killed for memory is a model result outside the smoke; a dead container is not.
            if state["Error"] or not state["Running"] or (state["OOMKilled"] and cfg["smoke"]):
                raise RuntimeError("container failed")
            # Docker keeps OOMKilled set after the first kill, so require this call to have died by SIGKILL.
            if state["OOMKilled"] and proc.returncode in (137, -9):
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
    # Memory exhaustion is a model result (protocol); only the smoke treats it as an undersized profile.
    if any(token in data for data in diagnostics for token in (b"Cannot allocate memory", b"MemoryError")):
        if cfg["smoke"]:
            raise RuntimeError("memory exhausted in smoke")
        event["memory_exhausted"] = True
    feedback["stderr"] = err[len(marker):][-3000:].decode(errors="replace")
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
        if tool == "delegate":
            feedback = delegate(out, cfg, folder, payload["arguments"], event)
        elif tool in ("submit", "run_python"):
            code = payload["arguments"]["code"].encode()
            if len(code) > run.MAX_SOURCE:
                raise ValueError("source too large")
            (folder / "task").symlink_to("../task")
            run.save(folder, "solver.py", code, event)
            with (out / "exec.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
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

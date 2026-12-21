"""Timed, multi-turn development calibration with a trusted text-only adapter."""

import argparse
from contextlib import suppress
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

from bench import run


INSTRUCTIONS = """Design an equivalent combinational AIG with as few reachable ANDs as possible.
Each turn return only executable Python 3 source. It runs offline in /work with Python stdlib.
You may write, replace and execute any tools there. Files persist across turns except solver.py,
which is replaced by your reply. Import the supplied function with 'from function import f'.
Submit one ASCII AIGER on stdout (aag M I 0 O A, then input literals, output literals, then
AND triples, one per line). Use at most 100000 gates and 8 MiB. Send diagnostics to stderr.
The host checks every input, reports the first failing packed input and keeps your best valid
candidate. Submit a complete working solution now. On later turns fix errors or improve area.
For a small change, previous source is available at /work/previous.py after the first turn.
"""


def ask(adapter, model, folder, prompt, deadline):
    # Only the trusted outer adapter runs on the host. Its descendants share the deadline.
    with (folder / "adapter.stderr").open("wb") as log:
        with subprocess.Popen([adapter, model], cwd=folder, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=log, start_new_session=True) as proc:
            try:
                data, _ = proc.communicate(prompt.encode(), timeout=run.remaining(deadline))
            except BaseException:
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                raise
            if proc.returncode:
                raise RuntimeError("adapter failed")
    reply = json.loads(data)
    if not isinstance(reply, dict) or reply.get("model") != model:
        raise ValueError("adapter returned a different model")
    code = reply.get("code")
    if not isinstance(code, str) or len(code.encode()) > run.MAX_SOURCE:
        raise ValueError("expected Python source within the source limit")
    return code, reply.get("usage")


def trim_aag_tail(data):
    """Remove only redundant whole LF/CRLF lines. A binary delta can itself end in LF."""
    if not data.startswith(b"aag ") or not data.endswith((b"\n\n", b"\n\r\n")):
        return data
    start = len(data.rstrip(b"\r\n"))
    if b"\r" in data[start:].replace(b"\r\n", b""):
        return data
    return data[:data.index(b"\n", start) + 1]


def prepare_submission(folder, turn):
    raw = run.read_file(folder / "candidate.aiger", run.MAX_AIGER)
    data = trim_aag_tail(raw)
    if len(data) != len(raw):
        run.save(folder, "candidate.raw", raw, turn)
        run.save(folder, "candidate.aiger", data, turn)
        turn["trimmed_lines"] = raw.count(b"\n", len(data))
        turn["first_trimmed_line"] = data.count(b"\n") + 1


def submit(docker, name, folder, case, truth, deadline, turn):
    # Confirm the interpreter actually started before attributing a nonzero exit to the solver.
    boot = "import sys\nprint('solver started', file=sys.stderr, flush=True)\n" + run.SOLVER_BOOT
    command = [*docker, "exec", "-i", name, "python3", "-I", "-B", "-c", boot]
    candidate = folder / "candidate.aiger"
    log_path = folder / "solver.stderr"
    with candidate.open("wb") as output, log_path.open("wb") as log:
        proc = subprocess.run(command, input=run.solver_input(folder), stdout=output, stderr=log,
                              timeout=run.remaining(deadline), preexec_fn=run.limit_output)
    run.remaining(deadline)
    oversized = candidate.stat().st_size > run.MAX_AIGER
    if oversized or log_path.stat().st_size > run.MAX_AIGER:
        turn["output_limit"] = True
        return "invalid_candidate" if oversized else "solver_failed"
    if proc.returncode:
        state = run.container_state(docker, name, deadline)
        with log_path.open("rb") as log:
            started = log.readline(64) == b"solver started\n"
        if not started or state["Error"] or not state["Running"]:
            raise RuntimeError("Docker exec failed, see the private turn log")
        turn["exit_code"] = proc.returncode
        return "solver_failed"
    prepare_submission(folder, turn)
    return run.judge(folder, case, truth, deadline, turn)


def solve(args, out, report):
    case = run.stage_task(args.case, out, report)
    truth = run.read_file(args.truth, run.MAX_TRUTH)
    run.preflight(out, case, report, truth)
    docker, limits = run.local_docker(out, report, args.image, args.resources, args.cpuset)
    task = out / "task"
    history = INSTRUCTIONS + "".join(
        f"\n{name}\n{(task / name).read_text(encoding='utf8')}\n" for name in run.PUBLIC_FILES)
    started = time.monotonic()
    deadline = started + args.timeout
    try:
        init = "import signal\nsignal.signal(signal.SIGINT, signal.SIG_IGN)\nsignal.pause()"
        with run.container(docker, report["versions"]["image_id"], deadline, init, limits) as name:
            run.checked([*docker, "start", name], run.remaining(deadline))
            for index in range(1, args.turns + 1):
                folder = out / f"turn-{index}"
                folder.mkdir()
                (folder / "task").symlink_to("../task", target_is_directory=True)
                turn = {"index": index, "artifacts": {}, "status": "pending"}
                report["turns"].append(turn)
                prompt = history + f"\nTurn {index}/{args.turns}. Remaining: {run.remaining(deadline):.1f} seconds.\n"
                run.save(folder, "prompt.txt", prompt.encode(), turn)
                code, turn["usage"] = ask(args.adapter, args.model, folder, prompt, deadline)
                run.remaining(deadline)
                if not code.strip():
                    turn["status"] = "no_submission"
                    turn["elapsed_seconds"] = time.monotonic() - started
                    history += "\nNo source received. Submit a complete Python program.\n"
                    continue
                run.save(folder, "solver.py", code.encode(), turn)
                turn["status"] = submit(docker, name, folder, case, truth, deadline, turn)
                turn["elapsed_seconds"] = time.monotonic() - started
                candidate = (folder / "candidate.aiger").read_bytes()
                diagnostics = (folder / "solver.stderr").read_bytes()
                turn["artifacts"]["candidate.aiger"] = run.digest(candidate)
                turn["artifacts"]["solver.stderr"] = run.digest(diagnostics)
                verdict = turn.get("verdict", {})
                best = report.get("verdict")
                if turn["status"] == "passed" and (not best or verdict["ands"] < best["ands"]):
                    run.save(out, "candidate.aiger", candidate, report)
                    report.update(verdict=verdict, best_turn=index)
                history += (f"\nPrevious source:\n{code}\nHost verdict: {turn['status']} "
                            f"{json.dumps(verdict)}\nstderr tail:\n{diagnostics[-2000:].decode(errors='replace')}\n")
                print(index, turn["status"], verdict, flush=True)
                if turn.get("output_limit"):
                    # The CLI may have disconnected while the container process still runs.
                    report["stop_reason"] = "output_limit"
                    break
            else:
                report["stop_reason"] = "turn_limit"
    except subprocess.TimeoutExpired:
        report["stop_reason"] = "timeout"
        if report["turns"] and report["turns"][-1]["status"] == "pending":
            report["turns"][-1]["status"] = "timeout"
    finally:
        report["elapsed_seconds"] = time.monotonic() - started
    if "best_turn" in report:
        return "passed"
    return "timeout" if report["stop_reason"] == "timeout" else report["turns"][-1]["status"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", type=Path)
    parser.add_argument("--truth", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--image", required=True, help="local Docker image or image ID")
    parser.add_argument("--resources", type=Path, required=True,
                        help="container resource profile, e.g. configs/resources/e0-cpu.json")
    parser.add_argument("--cpuset", help="host cores to pin the solver container to, e.g. 16-19")
    parser.add_argument("--adapter", type=Path, required=True, help="trusted outer model adapter")
    parser.add_argument("--model", required=True)
    parser.add_argument("--timeout", type=float, required=True)
    parser.add_argument("--turns", type=int, required=True)
    args = parser.parse_args()
    if args.turns < 1 or not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("positive turns and a finite positive timeout required")
    if "fable" in args.model.lower():
        parser.error("disallowed model")
    args.adapter = args.adapter.resolve()
    out = args.output.resolve()
    try:
        out.mkdir(mode=0o700)
    except OSError as error:
        parser.exit(2, f"{error}\n")
    report = {"schema": 1, "mode": "calibration", "model": args.model, "timeout_seconds": args.timeout,
              "turn_limit": args.turns, "turns": [], "artifacts": {},
              "versions": {"python": sys.version.split()[0]}}
    try:
        run.require_file(args.truth)
        run.require_file(args.adapter)
        if not os.access(args.adapter, os.X_OK):
            raise ValueError("adapter must be executable")
        for key, path in (("loop", Path(__file__)), ("runner", Path(run.__file__)),
                          ("verifier", run.ROOT / "bench/verify.py"), ("adapter", args.adapter)):
            report["versions"][key + "_sha256"] = run.digest(path.read_bytes())
        report["status"] = solve(args, out, report)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        report.update(status="infrastructure_error", error=str(error))
        if report["turns"] and report["turns"][-1]["status"] == "pending":
            report["turns"][-1]["status"] = "infrastructure_error"
    (out / "run.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(report["status"])
    if report["status"] == "passed":
        return 0
    return 2 if report["status"] == "infrastructure_error" else 1


if __name__ == "__main__":
    sys.exit(main())

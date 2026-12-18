"""Run the real pi client through harness.adapters against a fake provider (no model is called).

    python3 -m tests.pi_retry_smoke --config configs/batches/e2-explore.json --out /var/tmp/aig-lab/NAME

Checks that pi reads the retry policy of the batch config from the run's private agent
directory, that harness/pi.ts makes Codex's "Request blocked." retryable before pi decides,
and that only a successful retry clears the error.
"""

import argparse
import json
from pathlib import Path
import time
from unittest.mock import patch

from harness import adapters
from harness.common import ROOT, dump, read

FAKE = Path(__file__).resolve().parent / "fixtures/fake_provider.ts"
SPEC = dict(adapter="pi", provider="fake", model="fake", effort="off", allowed_responses=["fake"])


def scenario(root, policy, environment, name, plan):
    out = root / name / "run"
    out.mkdir(parents=True)
    cfg = dict(key=name, model=SPEC, children=0, provider_retry=policy, environment=environment)
    dump(out / "config.json", cfg)
    real = adapters.command
    with patch.object(adapters, "command", lambda *a, **k: [*real(*a, **k), "-e", str(FAKE)]), \
            patch.dict("os.environ", FAKE_PLAN=plan):
        report = adapters.harness(out, "Say done.", time.monotonic() + 120)
    leaked = [str(p) for p in out.rglob("*") if p.is_symlink() or p.name == "auth.json"]
    return dict(plan=plan, failure=report.get("failure"), error=report.get("error"),
                text=report.get("text"), settings=report.get("pi_settings"), leaked=leaked,
                retries=[{k: r.get(k) for k in ("event", "attempt", "max_attempts", "delay_ms", "success", "error")}
                         for r in report["provider_retries"]])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    raw = read(args.config)
    policy = raw["provider_retry"]
    environment = read(ROOT / "configs/versions" / raw["version"] / "environment.json")
    args.out.mkdir(mode=0o700)
    n, base = policy["max_retries"], policy["base_delay_ms"]
    results = {
        "retried": scenario(args.out, policy, environment, "retried", "blocked,ok"),
        "exhausted": scenario(args.out, policy, environment, "exhausted", ",".join(["blocked"] * (n + 1))),
        "other": scenario(args.out, policy, environment, "other", "other"),
    }
    dump(args.out / "summary.json", dict(policy=policy, results=results))
    ok = results["retried"]
    checks = {
        "retry clears its error": ok["failure"] is None and ok["error"] is None and ok["text"] == "done"
        and [r["event"] for r in ok["retries"]] == ["start", "end"] and ok["retries"][1]["success"],
        "pi read the config policy": [r["delay_ms"] for r in results["exhausted"]["retries"] if r["event"] == "start"]
        == [base * 2 ** i for i in range(n)]
        and all(r["max_attempts"] == n for r in results["exhausted"]["retries"] if r["event"] == "start"),
        "exhausted retries stay an error": results["exhausted"]["error"] == "Codex error: Request blocked."
        and results["exhausted"]["failure"] == "model client failed"
        and results["exhausted"]["retries"][-1]["success"] is False,
        "other errors are not retried": results["other"]["retries"] == []
        and results["other"]["failure"] == "model client failed",
        "no credentials in run output": not any(r["leaked"] for r in results.values()),
    }
    print(json.dumps(dict(checks=checks, results=results), indent=2))
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())

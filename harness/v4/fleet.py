"""Use the V3 tools and budgets; collect the container-only engine trace before teardown."""
import base64
import json
import uuid

from agentq.freehand import run


class Fleet(run.Freehand):
    def halt(self, reason, kill=False):
        if reason in {"subscription switched to paid overage", "subscription limit reached",
                      "provider limit ended an agent"}:
            (self.out.parent / "quota.stop").touch()
            kill = True
        super().halt(reason, kill)

    def limited(self):
        if (self.out.parent / "quota.stop").exists():
            self.halt("subscription limit reached", kill=True)
            return True
        return super().limited()

    def command(self, task, spec):
        cmd = super().command(task, spec)
        settings = json.loads(cmd[-2])
        settings["gate"] = self.cfg["rules"]["gate"] | {"marker": str(self.out.parent / "quota.stop")}
        if "shell" in self.cfg["rules"]:
            settings["shell"] = self.cfg["rules"]["shell"]
        cmd[-3:] = ["harness.v4.client", json.dumps(settings), cmd[-1]]
        return cmd

    def attend(self, watched, task, spec):
        played = super().attend(watched, task, spec)
        # Do not make a missing or damaged trace a reason to repeat a model result.
        if not played:
            return played
        dest = spec["attempt"] / "engine.calls"
        try:
            size = self.chunk // 4 * 3
            with dest.open("xb") as stream:
                while True:
                    command = ('if test -f /agentq/.calls; then '
                               'dd if=/agentq/.calls bs="$1" skip="$2" count=1 status=none | base64 -w0; fi')
                    job = self.client.run(task, uuid.uuid4().hex, ["sh", "-c", command, "sh", str(size),
                                                                   str(stream.tell() // size)])
                    if job["exit"] or job["state"] != "done" or job["truncated"]:
                        raise ValueError("incomplete trace")
                    chunk = base64.b64decode(job["output"] or "", validate=True)
                    stream.write(chunk)
                    if len(chunk) < size:
                        break
                    if stream.tell() > self.cfg["rules"]["trace_limit"]:
                        raise ValueError("trace overflow")
        except Exception as exc:
            dest.with_suffix(".missing").write_text(type(exc).__name__)
        return played


if __name__ == "__main__":
    run.main(Fleet)

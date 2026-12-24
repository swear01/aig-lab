"""One bounded ABC session per worker. The guest keeps graph files on tmpfs."""

from contextlib import suppress
import os
import select
import subprocess
import time


class Session:
    def __init__(self, limit):
        self.limit = limit
        self.process = None
        self.remaining = 0

    def close(self):
        if self.process:
            p, self.process = self.process, None
            p.kill()
            p.wait()
            # A failed flush leaves bytes buffered. Closing the same pipe
            # must not mask the original failure or leak the read end.
            try:
                with suppress(BrokenPipeError):
                    p.stdin.close()
            finally:
                p.stdout.close()

    def run(self, command, timeout):
        deadline = time.monotonic() + timeout
        if not self.process or not self.remaining:
            self.close()
            self.process = subprocess.Popen(
                ["stdbuf", "-oL", "abc", "-f", "/dev/stdin"], stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            self.remaining = self.limit
        self.remaining -= 1
        # source() stops on the first failed command. A line of its own
        # fences the write, so a partially written graph is never consumed.
        marker = b"RELAY_DONE"
        p = self.process
        try:
            p.stdin.write(command.encode() + b"\necho " + marker + b"\n")
            p.stdin.flush()
            tail = b""
            while True:
                wait = deadline - time.monotonic()
                if wait <= 0 or not select.select([p.stdout], [], [], wait)[0]:
                    raise subprocess.TimeoutExpired(command, timeout)
                chunk = os.read(p.stdout.fileno(), 65536)
                if not chunk:
                    raise BrokenPipeError()
                tail += chunk
                if marker in tail:
                    return
                tail = tail[-len(marker):]
        except BrokenPipeError:
            self.close()
            raise subprocess.CalledProcessError(1, command) from None
        except BaseException:
            self.close()
            raise

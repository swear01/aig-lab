"""A single host-wide FIFO of Flash compute leases. Closing the socket returns a lease."""

from collections import deque, OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack
from pathlib import Path
import selectors
import socket
import tempfile

from harness import slots


def _serve(listener, stop, cpusets):
    free = deque(cpusets)
    waiting = OrderedDict()
    active = {}
    with listener, selectors.DefaultSelector() as selector:
        selector.register(listener, selectors.EVENT_READ)
        selector.register(stop, selectors.EVENT_READ)
        try:
            while True:
                events = selector.select()
                if any(key.fileobj is stop for key, _ in events):
                    return
                for key, _ in events:
                    client = key.fileobj
                    if client is listener:
                        try:
                            client, _ = listener.accept()
                        except (BlockingIOError, ConnectionAbortedError):
                            continue
                        waiting[client] = None
                        client.setblocking(False)
                        selector.register(client, selectors.EVENT_READ)
                    else:
                        try:
                            # Drop malformed waiters like cancellations. An active sender may still
                            # own busy cores, so fail the pool and disconnect everyone in finally.
                            if client.recv(1) and client in active:
                                raise RuntimeError("unexpected data on Flash lease socket")
                        except ConnectionResetError:
                            pass
                        selector.unregister(client)
                        client.close()
                        if client in active:
                            free.append(active.pop(client))
                        else:
                            del waiting[client]
                while free and waiting:
                    client, _ = waiting.popitem(last=False)
                    active[client] = free.popleft()
                    try:
                        client.sendall(active[client].encode())
                    except ConnectionError:  # Cancelled between accept and grant.
                        selector.unregister(client)
                        client.close()
                        free.appendleft(active.pop(client))
        finally:
            for client in (*waiting, *active):
                client.close()


@contextmanager
def pool(root, batch, profile):
    """Yield a private SOCK_SEQPACKET endpoint; each connection receives one cpuset."""
    cpusets = batch["cpusets"]
    slots.validate_slots(profile, cpusets)
    with ExitStack() as stack:
        stack.enter_context(slots.batch_lock(slots.LOCK_ROOT, "flash-pool"))
        for cpuset in cpusets:
            stack.enter_context(slots.reserve(profile, cpuset))
        directory = stack.enter_context(tempfile.TemporaryDirectory(dir=slots.LOCK_ROOT))
        path = str(Path(directory) / "queue")
        listener = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET))
        listener.bind(path)
        listener.listen()
        listener.setblocking(False)
        stop, wake = map(stack.enter_context, socket.socketpair())
        server = stack.enter_context(ThreadPoolExecutor(max_workers=1))
        task = server.submit(_serve, listener, stop, cpusets)
        try:
            yield path
        finally:
            wake.close()
            task.result()

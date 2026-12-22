"""Run the broker: python3 -m agentq --config FILE --state DIR --socket PATH"""

import argparse
import fcntl
import logging
import os
from pathlib import Path
import signal
import threading

from . import config
from .broker import Broker
from .docker import BackendError, Docker
from .server import Server
from .store import Store


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--socket", required=True, type=Path)
    parser.add_argument("--runtime", default="/var/run/docker.sock", help="Docker or Podman API socket")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = config.load(args.config)
    os.umask(0o077)
    args.state.mkdir(parents=True, exist_ok=True)
    if not args.socket.absolute().parent.is_dir():
        parser.exit(1, "the socket directory does not exist\n")
    locks = [open(path, "w") for path in (args.state / "lock", f"{args.socket}.lock")]
    try:
        for lock in locks:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        parser.exit(1, "another broker is using this state directory or socket\n")
    broker = Broker(cfg, Store(args.state / "state.db"),
                    lambda cfg, instance: Docker(cfg, instance, args.runtime), args.state)
    try:
        broker.backend.check()
    except BackendError as error:
        parser.exit(1, f"{error}\n")
    broker.recover()
    stop = threading.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: stop.set())
    server = Server(str(args.socket), broker)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    logging.getLogger("agentq").info("instance %s ready", broker.instance)
    # Stopping leaves containers in place. The next broker with this state directory picks them up.
    broker.serve(stop)
    server.shutdown()


if __name__ == "__main__":
    main()

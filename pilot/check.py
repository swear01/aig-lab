"""Host-side diagnostic. Read data only, never import model code."""
from pathlib import Path
import hashlib
import json
import sys

from bench.verify import verify


def check(graph, truth):
    expected = [(x & 127) * (x >> 7) for x in range(16384)]
    rows = [bytes(48 + ((v >> i) & 1) for v in reversed(expected)) for i in range(14)]
    if truth.splitlines() != rows:
        raise ValueError("independent table does not match public specification")
    result = verify(graph, truth)
    result["passed"] = result["equivalent"] and result["depth"] <= 64
    result["input_count"] = len(expected)
    result["aiger_sha256"] = hashlib.sha256(graph).hexdigest()
    return result


if __name__ == "__main__":
    graph, truth = map(Path, sys.argv[1:])
    result = check(graph.read_bytes(), truth.read_bytes())
    print(json.dumps(result))
    sys.exit(0 if result["passed"] else 1)

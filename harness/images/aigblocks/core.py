"""Graph loading, temporary files and tool calls shared by the blocks."""

from contextlib import contextmanager
from pathlib import Path
import subprocess
import tempfile

from aigtools import Aig


class ToolError(RuntimeError):
    """A tool failed, timed out or wrote no usable graph."""


class DepthError(ToolError):
    """No graph within the depth limit was found. .graph is the shallowest one."""

    def __init__(self, message, graph):
        super().__init__(message)
        self.graph = graph


def load(source):
    """Return source as an Aig. source is an Aig or the path of an AIGER file."""
    if isinstance(source, Aig):
        return source
    try:
        return Aig.read(source)
    except (OSError, ValueError) as error:
        raise ToolError(f"cannot read {source}: {error}") from None


@contextmanager
def workdir():
    with tempfile.TemporaryDirectory(prefix="aigblocks-") as path:
        yield Path(path)


def run(argv, timeout=None, cwd=None):
    """Run a tool and return its output. A nonzero status or a timeout raises ToolError."""
    try:
        done = subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=timeout, cwd=cwd)
    except subprocess.TimeoutExpired:
        raise ToolError(f"{argv[0]} timed out after {timeout:.0f}s") from None
    except OSError as error:
        raise ToolError(f"cannot run {argv[0]}: {error}") from None
    output = done.stdout + done.stderr
    if done.returncode:
        raise ToolError(f"{argv[0]} exited {done.returncode}: {output.strip()[-2000:]}")
    return output


def result(path, output, tool):
    if not path.exists():
        raise ToolError(f"{tool} wrote no graph: {output.strip()[-2000:]}")
    return load(path)

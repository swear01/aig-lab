"""Executed inside the solver container. The host never extracts this stream."""

import os
from pathlib import Path
import stat
import sys
import tarfile

root = Path("/work")
with tarfile.open(fileobj=sys.stdout.buffer, mode="w|gz", compresslevel=1) as output:
    for folder, _, files in os.walk(root, followlinks=False):
        for name in files:
            path = Path(folder) / name
            try:
                if stat.S_ISREG(path.lstat().st_mode):
                    output.add(path, arcname=str(path.relative_to(root)), recursive=False)
            except (OSError, ValueError):
                continue

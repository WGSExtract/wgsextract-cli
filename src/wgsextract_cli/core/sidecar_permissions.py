"""Modes for new genomic copies and indexes, independent of tool staging."""

import os
import stat
from pathlib import Path
from tempfile import TemporaryDirectory

from .paths import PathInput


def apply_source_read_mode(output: PathInput, source: PathInput) -> None:
    if os.name == "nt":
        return
    output = Path(output)
    allowed_reads = stat.S_IMODE(Path(source).stat().st_mode) & 0o444
    # Let the kernel apply the umask (and directory's default ACL); never change
    # the process-wide umask to read it, since jobs can run concurrently.
    with TemporaryDirectory(dir=output.parent, prefix=".wgse_mode_") as folder:
        fd = os.open(Path(folder) / "mode", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
        try:
            normal_mode = stat.S_IMODE(os.fstat(fd).st_mode)
        finally:
            os.close(fd)
    output.chmod(normal_mode & (0o222 | allowed_reads))

"""Modes for new genomic copies and indexes, independent of tool staging."""

import os
import stat
from pathlib import Path
from tempfile import TemporaryDirectory

from .paths import PathInput


def apply_source_read_mode(
    output: PathInput, source: PathInput, *, restrict_only: bool = False
) -> None:
    if os.name == "nt":
        return
    output = Path(output)
    allowed_reads = stat.S_IMODE(Path(source).stat().st_mode) & 0o444
    if restrict_only:
        allowed_reads &= output.stat().st_mode
    # Let the kernel apply the umask (and directory's default ACL); never change
    # the process-wide umask to read it, since jobs can run concurrently.
    with TemporaryDirectory(dir=output.parent, prefix=".wgse_mode_") as folder:
        fd = os.open(Path(folder) / "mode", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
        try:
            normal_mode = stat.S_IMODE(os.fstat(fd).st_mode)
        finally:
            os.close(fd)
    mode = normal_mode & (0o200 | allowed_reads)
    if _has_extended_acl(output):
        # An inherited ACL can name readers the source never had, and chmod only
        # sets its mask; keep the copy to its owner instead.
        mode &= 0o600
    output.chmod(mode)


def _has_extended_acl(path: Path) -> bool:
    getxattr = getattr(os, "getxattr", None)
    if getxattr is None:
        return False
    try:
        getxattr(path, "system.posix_acl_access", follow_symlinks=False)
    except OSError:
        return False
    return True

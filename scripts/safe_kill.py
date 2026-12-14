"""Canonical POSIX process-group signalling guard for standalone scripts (#2711)."""

from __future__ import annotations

import os
from collections.abc import Callable


def require_valid_posix_pgid(
    value: object, *, label: str = "POSIX process group id"
) -> int:
    """Return ``value`` only when it is an exact ``int > 1``, else raise ``ValueError``."""
    if type(value) is int and value > 1:
        return value
    raise ValueError(
        f"Refusing to signal invalid {label}: {value!r} ({type(value).__name__})"
    )


def safe_killpg(pgid: object, sig: int) -> bool:
    """Signal POSIX process group ``pgid`` after rejecting non-ints and ``pgid <= 1``."""
    valid_pgid = require_valid_posix_pgid(pgid)
    killpg: Callable[[int, int], None] | None = getattr(os, "killpg", None)
    if killpg is None:
        return False
    killpg(valid_pgid, sig)
    return True


def safe_kill_pid(pid: object, sig: int) -> bool:
    """Signal POSIX process ``pid`` after rejecting non-ints and ``pid <= 1``."""
    valid_pid = require_valid_posix_pgid(pid, label="POSIX process id")
    os.kill(valid_pid, sig)
    return True

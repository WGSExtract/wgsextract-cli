"""POSIX descriptor limits inherited by external tools."""

import sys

try:
    import resource
except ImportError:  # Windows
    resource = None  # type: ignore[assignment]

_SAFE_NOFILE = 4096


def raise_nofile_limit() -> int | None:
    """Raise only the soft limit, returning the effective limit (None if unbounded
    or unavailable). Never lower a limit or change the hard limit."""
    if sys.platform == "win32" or resource is None:
        return None
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    except (OSError, ValueError):
        return None
    if soft == resource.RLIM_INFINITY:
        return None
    target = _SAFE_NOFILE if hard == resource.RLIM_INFINITY else min(hard, _SAFE_NOFILE)
    if target > soft:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
        except (OSError, ValueError):
            pass
        else:
            return target
    return soft


def open_file_limit_hint(minimum: int) -> str:
    return (
        f"Raise the shell's soft open-file limit (for example, `ulimit -Sn {minimum}`) "
        "before starting WGS Extract; if the hard limit prevents this, "
        "contact your system administrator."
    )

"""Keep offline planning from recalling a user's cloud placeholders."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from .paths import PathInput, is_cloud_offline_path

_LOCAL_READS_ONLY: ContextVar[bool] = ContextVar("local_reads_only", default=False)


@contextmanager
def local_reads_only() -> Iterator[None]:
    """Use only local content, even in readers shared with execution."""
    token = _LOCAL_READS_ONLY.set(True)
    try:
        yield
    finally:
        _LOCAL_READS_ONLY.reset(token)


def may_read(path: PathInput) -> bool:
    """Check before opening a planning input; false means its contents are unknown.

    This is independent of path scope and of execution's input approval checks.
    """
    return not _LOCAL_READS_ONLY.get() or not is_cloud_offline_path(path)

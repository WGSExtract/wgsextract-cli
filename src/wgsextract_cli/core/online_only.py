"""Keep offline planning and unapproved reads from recalling cloud placeholders."""

import hashlib
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from . import execution_context
from .dataless_io import (
    OnlineOnlyError,
    with_dataless_materialization,
    without_dataless_materialization,
)
from .paths import PathInput, dataless_read_refused, is_cloud_offline_path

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


@contextmanager
def reference_read(path: PathInput) -> Iterator[None]:
    """Guard reference content reads in server jobs and offline planning."""
    context = execution_context.current()
    if not _LOCAL_READS_ONLY.get():
        if not context.server_job:
            yield
            return
        if execution_context.online_only_key(path) in context.approved_online_only:
            with with_dataless_materialization():
                yield
            return
    with without_dataless_materialization():
        if not may_read(path) or (
            context.server_job and execution_context.is_unapproved_online_only(path)
        ):
            raise OnlineOnlyError(path)
        try:
            yield
        except OSError as error:
            if dataless_read_refused(error):
                raise OnlineOnlyError(path) from error
            raise


@contextmanager
def indexed_fasta_read(path: PathInput) -> Iterator[None]:
    """Guard the FASTA and the indexes an external reader may open."""
    with (
        reference_read(f"{path}.fai"),
        reference_read(f"{path}.gzi"),
        reference_read(path),
    ):
        yield


def reference_sha256(path: Path) -> str:
    """Hash installed reference bytes only once they are safe to read."""
    digest = hashlib.sha256()
    with reference_read(path), path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()

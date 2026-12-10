"""Keep offline planning and unapproved reads from recalling cloud placeholders."""

import hashlib
import os
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from . import execution_context
from .dataless_io import (
    OnlineOnlyError,
    with_dataless_materialization,
    without_dataless_materialization,
)
from .paths import (
    ONLINE_ONLY_APPROVAL_FLAG,
    PathInput,
    absolute_path,
    dataless_read_refused,
    is_cloud_offline_path,
)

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


def guards_reference_reads() -> bool:
    context = execution_context.current()
    return context.cli_run or context.server_job


def refuse_cli_reference_reads(paths: Iterable[PathInput]) -> None:
    """Report the exact paths that still need approval, once each."""
    unapproved = {
        execution_context.online_only_key(path): absolute_path(path)
        for path in paths
        if execution_context.is_unapproved_online_only(path)
    }
    if unapproved:
        first, *rest = unapproved.values()
        raise OnlineOnlyError(first, *rest, approval_flag=ONLINE_ONLY_APPROVAL_FLAG)


def child_args() -> list[str]:
    """Forward exact file approvals, not server-only unconfirmed references."""
    return [
        f"{ONLINE_ONLY_APPROVAL_FLAG}={path}"
        for path in sorted(execution_context.current().approved_online_only)
        if os.path.isabs(path)
    ]


@contextmanager
def reference_read(path: PathInput) -> Iterator[None]:
    """Guard reference content reads in CLI runs, server jobs and planning."""
    planning = _LOCAL_READS_ONLY.get()
    context = execution_context.current()
    if not planning:
        if not (context.cli_run or context.server_job):
            yield
            return
        if execution_context.online_only_key(path) in context.approved_online_only:
            with with_dataless_materialization():
                yield
            return
    flag = ONLINE_ONLY_APPROVAL_FLAG if context.cli_run and not planning else None
    reported_path = absolute_path(path) if flag else path
    with without_dataless_materialization():
        if is_cloud_offline_path(path):
            raise OnlineOnlyError(reported_path, approval_flag=flag)
        try:
            yield
        except OSError as error:
            if dataless_read_refused(error):
                raise OnlineOnlyError(reported_path, approval_flag=flag) from error
            raise


def reference_sha256(path: Path) -> str:
    """Hash installed reference bytes only once they are safe to read."""
    digest = hashlib.sha256()
    with reference_read(path), path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()

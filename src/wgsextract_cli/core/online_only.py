"""Keep offline planning and unapproved reads from recalling cloud placeholders."""

import hashlib
import os
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from . import execution_context, read_scope
from ._bgzf_magic import is_bgzf_stream
from .dataless_io import (
    OnlineOnlyError,
    with_dataless_materialization,
    without_dataless_materialization,
)
from .errors import UsageError
from .folder_scope import is_network_path
from .paths import (
    ONLINE_ONLY_APPROVAL_FLAG,
    PathInput,
    cloud_placeholders_supported,
    dataless_read_refused,
    is_cloud_offline,
    is_cloud_offline_path,
)

_LOCAL_READS_ONLY: ContextVar[bool] = ContextVar("local_reads_only", default=False)


@contextmanager
def local_reads_only() -> Iterator[None]:
    """Use only local content, even in readers shared with execution."""
    token = _LOCAL_READS_ONLY.set(True)
    try:
        with without_dataless_materialization():
            yield
    finally:
        _LOCAL_READS_ONLY.reset(token)


def is_local_reads_only() -> bool:
    """Whether the current planning/preflight scope forbids online-only reads."""
    return _LOCAL_READS_ONLY.get()


def may_read(path: PathInput) -> bool:
    """Check before opening a planning input; false means its contents are unknown.

    This is independent of path scope and of execution's input approval checks.
    """
    return not _LOCAL_READS_ONLY.get() or not is_cloud_offline_path(path)


def guards_reference_reads() -> bool:
    context = execution_context.current()
    return context.cli_run or context.server_job


def _ambiguous_reference_path(path: Path) -> UsageError:
    return UsageError(
        f"Reference paths must not contain '..' components: {path}. "
        "Use a path to the intended file without '..'."
    )


def reference_approval_path(path: PathInput) -> Path:
    """An explicit CLI approval must identify a path without parent components."""
    absolute = Path(path).absolute()
    if ".." in absolute.parts:
        raise _ambiguous_reference_path(absolute)
    return absolute


def cli_reference_is_online_only(path: PathInput) -> bool:
    """Reject ambiguous spellings only when a cloud approval could be needed."""
    absolute = Path(path).absolute()
    if ".." not in absolute.parts or not cloud_placeholders_supported():
        return is_cloud_offline_path(absolute)
    with without_dataless_materialization():
        try:
            info = absolute.stat()
        except (FileNotFoundError, NotADirectoryError):
            return False  # An absent optional sidecar cannot need approval.
        except OSError as error:
            raise _ambiguous_reference_path(absolute) from error
    if is_cloud_offline(info):
        raise _ambiguous_reference_path(absolute)
    return False


def refuse_cli_reference_reads(paths: Iterable[PathInput]) -> None:
    """Report the exact paths that still need approval, once each."""
    unapproved = {
        execution_context.online_only_key(path): path
        for path in (Path(candidate).absolute() for candidate in paths)
        if cli_reference_is_online_only(path)
        and not execution_context.has_online_only_approval(path)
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
    if context.cli_run:
        path = Path(path).absolute()
    if not planning:
        if not (context.cli_run or context.server_job):
            yield
            return
        if execution_context.has_online_only_approval(path):
            with with_dataless_materialization():
                yield
            return
    with _local_reference_reads((path,), fallback=path):
        yield


@contextmanager
def fasta_body_read(path: PathInput, *, sample: bool) -> Iterator[None]:
    """A CLI user's selected sample body needs no additional approval."""
    context = execution_context.current()
    if (
        sample
        and context.cli_run
        and not context.server_job
        and not _LOCAL_READS_ONLY.get()
    ):
        yield
        return
    with reference_read(path):
        yield


def fasta_index_candidates(fasta: Path) -> tuple[Path, ...]:
    """Plan offline; keep the BGZF index when the body's format is unknown."""
    indexes = (Path(f"{fasta}.fai"),)
    gzi = Path(f"{fasta}.gzi")
    if is_network_path(str(fasta)):
        return (*indexes, gzi)
    if not read_scope.may_follow(gzi) or not gzi.is_file():
        return indexes
    if read_scope.may_follow(fasta) and fasta.is_file():
        try:
            with local_reads_only(), reference_read(fasta), fasta.open("rb") as source:
                if not is_bgzf_stream(source):
                    return indexes
        except (OSError, OnlineOnlyError):
            pass
    return (*indexes, gzi)


@contextmanager
def _local_reference_reads(
    unapproved: Iterable[PathInput], *, fallback: PathInput
) -> Iterator[None]:
    cli_run = execution_context.current().cli_run
    flag = (
        ONLINE_ONLY_APPROVAL_FLAG if cli_run and not _LOCAL_READS_ONLY.get() else None
    )
    is_online_only = cli_reference_is_online_only if cli_run else is_cloud_offline_path
    with without_dataless_materialization():
        for path in unapproved:
            if is_online_only(path):
                raise OnlineOnlyError(path, approval_flag=flag)
        try:
            yield
        except OSError as error:
            if dataless_read_refused(error):
                if cli_run:
                    reference_approval_path(fallback)
                raise OnlineOnlyError(fallback, approval_flag=flag) from error
            raise


@contextmanager
def reference_reads(*paths: PathInput) -> Iterator[None]:
    """Guard multiple reference files an external reader may open together."""
    if not paths:
        yield
        return
    planning = _LOCAL_READS_ONLY.get()
    context = execution_context.current()
    if not planning and not (context.cli_run or context.server_job):
        yield
        return
    normalized = tuple(
        Path(path).absolute() if context.cli_run else Path(path) for path in paths
    )
    approved: list[Path] = []
    unapproved: list[Path] = []
    for path in normalized:
        if planning or not execution_context.has_online_only_approval(path):
            unapproved.append(path)
        else:
            approved.append(path)
    if not unapproved:
        with with_dataless_materialization():
            yield
        return
    cli_run = context.cli_run
    flag = ONLINE_ONLY_APPROVAL_FLAG if cli_run and not planning else None
    is_online_only = cli_reference_is_online_only if cli_run else is_cloud_offline_path
    with without_dataless_materialization():
        for path in unapproved:
            if is_online_only(path):
                raise OnlineOnlyError(path, approval_flag=flag)
    for path in approved:
        if is_cloud_offline_path(path):
            # The macOS policy is thread-wide. Materialize each approved file
            # on its own before disabling materialization for the combined read.
            with reference_read(path), path.open("rb") as source:
                source.read(1)
    with _local_reference_reads(unapproved, fallback=unapproved[0]):
        yield


@contextmanager
def indexed_fasta_read(path: PathInput) -> Iterator[None]:
    """Guard the FASTA and the indexes an external reader may open."""
    planning = _LOCAL_READS_ONLY.get()
    if not planning and not guards_reference_reads():
        yield
        return
    fasta = Path(path)
    if execution_context.current().cli_run:
        fasta = fasta.absolute()
    with reference_read(fasta), fasta.open("rb") as source:
        bgzf = is_bgzf_stream(source)
    indexes = [Path(f"{fasta}.fai")]
    if bgzf:
        indexes.append(Path(f"{fasta}.gzi"))
    unapproved = []
    for candidate in indexes:
        if planning or not execution_context.has_online_only_approval(candidate):
            unapproved.append(candidate)
        elif is_cloud_offline_path(candidate):
            # The macOS policy is thread-wide. Materialize each approved file
            # on its own before disabling materialization for the combined read.
            with reference_read(candidate), candidate.open("rb") as source:
                source.read(1)
    if planning or not execution_context.has_online_only_approval(fasta):
        unapproved.append(fasta)
    with _local_reference_reads(unapproved, fallback=fasta):
        yield


def reference_sha256(path: Path) -> str:
    """Hash installed reference bytes only once they are safe to read."""
    digest = hashlib.sha256()
    with reference_read(path), path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()

"""The running operation's state, scoped to it rather than to the process.

An ``ExecutionContext`` holds what a command reads while it runs: the result
it records into, its progress callback and cancel token, where its tools'
stdout goes, the hook called before each tool starts, its configuration and
the key its tools are registered under for cancellation. It lives in a
``ContextVar``, so library calls on different threads each see their own;
``bound`` changes fields for the duration of a ``with`` block.

A new thread starts with an empty context. Worker threads that run part of a
command must start through ``context_thread`` or ``ContextThreadPoolExecutor``,
which run them in a copy of the starting thread's context, so they report to
the same result, honour the same cancellation and read the same settings.
"""

from __future__ import annotations

import contextlib
import contextvars
import os
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from wgsextract_cli.core._context_state import ConfigState, execution
from wgsextract_cli.core.paths import (
    PathInput,
    expand_path,
    is_cloud_offline_path,
)

if TYPE_CHECKING:
    import threading

    from wgsextract_cli.core._context_executor import (
        ContextThreadPoolExecutor as ContextThreadPoolExecutor,
    )
    from wgsextract_cli.core.operation_signals import CancelToken, ProgressCallback
    from wgsextract_cli.core.results import CommandResult


@dataclass(frozen=True)
class ExecutionContext:
    """What the running operation reads; ``None`` fields mean none is set.

    ``config`` None means the process's configuration (``use_config``);
    ``process_scope`` keys the tools this operation starts, so cancelling it
    stops only them."""

    result: CommandResult | None = None
    json_mode: bool = False
    progress: ProgressCallback | None = None
    cancel: CancelToken | None = None
    child_stdout_to_stderr: bool = False
    tool_hook: Callable[[Sequence[str]], None] | None = None
    config: ConfigState | None = None
    process_scope: object | None = None
    allow_downloads: bool | None = None
    network_mode: str | None = None
    allow_large_download: bool = False
    public_http_origins: frozenset[str] | None = None
    result_card: bool | None = None  # None: config.toml's result_card
    compression_threads: int | str | None = None  # None inherits config
    server_job: bool = False
    read_only: bool = False
    accession_names: bool = True  # NC_000001.11 may stand for chr1 (accession_scope)
    # Off when another input's names change how this run reads a file: it neither
    # stores what it measures nor reuses what other runs stored.
    share_measurements: bool = True
    cli_run: bool = False
    # Exact file approvals from server admission or the CLI's per-run flag.
    approved_online_only: frozenset[str] = frozenset()
    conversion_evidence: Mapping[str, Any] | None = None
    source_move_guard: Callable[[], contextlib.AbstractContextManager[None]] | None = (
        None
    )


_EMPTY = ExecutionContext()  # frozen, so a safe shared default


def current() -> ExecutionContext:
    """The running operation's context (an empty one outside any)."""
    return execution.get() or _EMPTY


def online_only_key(path: PathInput) -> str:
    """Name an approved file without resolving symlinks or collapsing ``..``.

    Server admission rejects parent components, but the CLI may inspect local
    paths that contain them. A path through a symlink and ``..`` may name a
    different file from the flattened spelling, so lookups keep them distinct.
    """
    return os.path.normcase(os.fspath(Path(expand_path(path)).absolute()))


def has_online_only_approval(path: PathInput) -> bool:
    """Match CLI approvals only for paths without ambiguous parent components."""
    context = current()
    if context.cli_run and not context.server_job:
        path = Path(path).absolute()
        if ".." in path.parts:
            # Discovery can see a candidate that admission never validated.
            return False
    return online_only_key(path) in context.approved_online_only


def is_unapproved_online_only(path: PathInput) -> bool:
    """True when ``path`` is an online-only file that this operation's
    admission did not disclose and the user did not approve: reading it would
    download it. Reference discovery must skip such files."""
    return is_cloud_offline_path(path) and not has_online_only_approval(path)


@contextlib.contextmanager
def bound(**changes: Any) -> Iterator[ExecutionContext]:
    """Run the block with these fields of the current context replaced."""
    context = replace(current(), **changes)
    token = execution.set(context)
    try:
        yield context
    finally:
        execution.reset(token)


def _reset_in_child() -> None:
    # A forked worker (a process pool) must not call the caller's progress
    # callback or cancel a copy of its token; the parent does both.
    context = current()
    if context.progress is not None or context.cancel is not None:
        execution.set(replace(context, progress=None, cancel=None))


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_in_child)


def context_thread(
    target: Callable[..., object],
    *,
    args: Iterable[Any] = (),
    kwargs: Mapping[str, Any] | None = None,
    name: str | None = None,
    daemon: bool | None = None,
) -> threading.Thread:  # noqa: TID251
    """A ``threading.Thread`` (not started) running ``target`` in a copy of
    the calling thread's context."""
    import threading

    context = contextvars.copy_context()
    return threading.Thread(  # noqa: TID251
        target=context.run,
        args=(target, *args),
        kwargs=dict(kwargs or {}),
        name=name,
        daemon=daemon,
    )


def __getattr__(name: str) -> object:
    # Reading the current config does not need an executor or its worker setup.
    if name == "ContextThreadPoolExecutor":
        from wgsextract_cli.core._context_executor import ContextThreadPoolExecutor

        return ContextThreadPoolExecutor
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

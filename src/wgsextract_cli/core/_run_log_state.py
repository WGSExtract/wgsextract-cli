"""Active run-log state and command recording hooks shared by subprocess helpers."""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType
from typing import Any

from wgsextract_cli.core import execution_context

_active_session: Any = None


def _live_run_log_module() -> ModuleType | None:
    """Return ``wgsextract_cli.core.run_log`` if already loaded, without importing it."""
    return sys.modules.get(f"{__package__}.run_log")


def set_active_run_log(session: Any) -> None:
    """Record the active ``RunLog`` session."""
    global _active_session
    _active_session = session


def _current_session() -> Any:
    if (mod := _live_run_log_module()) is not None:
        return getattr(mod, "_active", None)
    return _active_session


def _active_run_log_impl() -> bool:
    return _current_session() is not None


def active_run_log() -> bool:
    if (mod := _live_run_log_module()) is not None:
        patched = getattr(mod, "active_run_log", None)
        if callable(patched) and patched is not _active_run_log_impl:
            return bool(patched())
    return _active_run_log_impl()


def active_log_path() -> Path | None:
    """The persistent run log being written, if any."""
    session = _current_session()
    return session.path if session else None


def is_run_log_path(path: Path) -> bool:
    session = _current_session()
    return bool(
        session
        and path.resolve() in {session.path.resolve(), session.provenance.resolve()}
    )


@contextmanager
def tool_hook(hook: Callable[[Sequence[str]], None]) -> Iterator[None]:
    """Call ``hook`` with each external command just before it starts; the
    hook may raise to stop it starting."""
    with execution_context.bound(tool_hook=hook):
        yield


def _record_command_impl(command: Sequence[str]) -> None:
    context = execution_context.current()
    if context.tool_hook is not None:
        context.tool_hook(command)
    if context.result is not None:
        context.result.record_tool_command(command)
    session = _current_session()
    if session:
        session.record(command)


def record_command(command: Sequence[str]) -> None:
    if (mod := _live_run_log_module()) is not None:
        patched = getattr(mod, "record_command", None)
        if callable(patched) and patched is not _record_command_impl:
            patched(command)
            return
    _record_command_impl(command)

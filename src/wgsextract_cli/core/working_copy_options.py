"""Per-run working-copy CLI/server overrides without pulling in cache I/O."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import TypedDict

from wgsextract_cli.core.paths import absolute_path, expand_path


class WorkingCopyOverrides(TypedDict, total=False):
    working_copies: str
    working_copy_dir: str
    working_copy_max_size: float
    working_copy_idle_hours: float


_override: ContextVar[WorkingCopyOverrides | None] = ContextVar(
    "working_copy_override", default=None
)


@contextmanager
def working_copy_options(
    *,
    working_copies: str | None = None,
    working_copy_dir: str | Path | None = None,
    working_copy_max_size: float | None = None,
    working_copy_idle_hours: float | None = None,
) -> Iterator[None]:
    overrides: WorkingCopyOverrides = {}
    if working_copies is not None:
        overrides["working_copies"] = working_copies
    if working_copy_dir is not None:
        overrides["working_copy_dir"] = str(
            absolute_path(expand_path(working_copy_dir))
        )
    if working_copy_max_size is not None:
        overrides["working_copy_max_size"] = working_copy_max_size
    if working_copy_idle_hours is not None:
        overrides["working_copy_idle_hours"] = working_copy_idle_hours
    token = _override.set(overrides)
    try:
        yield
    finally:
        _override.reset(token)


def working_copy_overrides() -> WorkingCopyOverrides:
    """Snapshot explicit options for a child process or a server thread."""
    overrides = _override.get()
    return overrides.copy() if overrides is not None else {}


def working_copy_args() -> list[str]:
    """Forward only run-specific overrides to a child CLI, not config defaults."""
    return [
        item
        for name, value in working_copy_overrides().items()
        for item in ("--" + name.replace("_", "-"), str(value))
    ]

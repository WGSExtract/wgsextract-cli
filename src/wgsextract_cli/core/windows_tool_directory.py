"""Run Windows tools without path manifests in folders they cannot name."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from . import windows_native_paths


def tool_cannot_open(path: Path) -> bool:
    """Whether a native tool may be unable to open ``path`` as an argument."""
    return windows_native_paths.needs_utf8(str(path))


@contextmanager
def tool_directory(folder: Path, *, always: bool = False) -> Iterator[str | None]:
    """The working directory in which a tool can use plain relative names for
    the files in ``folder``, or None when it can be given their full paths.

    Windows keeps the working directory in Unicode, so a tool that reads its
    arguments in the ANSI code page still finds relative ASCII names there.
    """
    yield str(folder) if always or tool_cannot_open(folder) else None

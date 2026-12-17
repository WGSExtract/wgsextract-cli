"""Which recorded paths a run may follow.

A command that follows paths other runs recorded (``report`` reads the outputs
their manifests list) asks :func:`may_follow` first. A server job limits that
to the folders the server allows, so a manifest can't lead it elsewhere; on
the command line every path may be followed. The wgsextract subprocesses a
run starts (``analyze``'s steps, ``annotate chain``'s annotators) are
limited to the same folders: :func:`child_args` passes them on, and the
child's dispatcher applies them (:func:`from_argument`).
"""

from __future__ import annotations

import contextlib
import json
import os
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class _Scope:
    allows: Callable[[str], bool]
    folders: tuple[str, ...] | None  # None: not expressible as folders
    files: tuple[str, ...] = ()
    resolver: Callable[[str], Path | None] | None = None


_SCOPE: ContextVar[_Scope | None] = ContextVar("read_scope", default=None)


@contextmanager
def limited_to(
    allows: Callable[[str], bool],
    folders: Iterable[str | os.PathLike[str]] | None = None,
    *,
    files: Iterable[str | os.PathLike[str]] = (),
    resolver: Callable[[str], Path | None] | None = None,
) -> Iterator[None]:
    """Follow only the recorded paths ``allows`` accepts, until the end.
    ``folders`` are the folders it accepts, for subprocesses; without them a
    subprocess may follow nothing."""
    listed = None if folders is None else tuple(os.fspath(f) for f in folders)
    exact_files = tuple(os.fspath(f) for f in files)
    scope = _Scope(allows, listed, exact_files, resolver)
    token = _SCOPE.set(scope)
    try:
        yield
    finally:
        _SCOPE.reset(token)


def limited_to_folders(
    folders: Iterable[str | os.PathLike[str]],
    *,
    files: Iterable[str | os.PathLike[str]] = (),
) -> contextlib.AbstractContextManager[None]:
    """Follow only paths in ``folders`` (and exact canonical ``files``), as a
    server checks request paths."""
    from wgsextract_cli.core.folder_scope import FolderScope

    folder_list = [os.fspath(f) for f in folders]
    file_list = [os.fspath(f) for f in files]
    folder_scope = FolderScope(folder_list, files=file_list)
    return limited_to(
        folder_scope.allows,
        folder_list,
        files=file_list,
        resolver=folder_scope.resolve_allowed,
    )


def may_follow(path: str | os.PathLike[str]) -> bool:
    scope = _SCOPE.get()
    return scope is None or scope.allows(os.fspath(path))


def resolve_allowed(path: str | os.PathLike[str]) -> Path | None:
    """Resolve ``path`` within the active read scope without touching out-of-scope
    paths. Returns ``None`` if the path is refused by the active scope."""
    raw = os.fspath(path)
    scope = _SCOPE.get()
    if scope is None:
        return Path(os.path.realpath(raw))
    if scope.resolver is not None:
        return scope.resolver(raw)
    if not scope.allows(raw):
        return None
    if scope.folders is not None:
        from wgsextract_cli.core.folder_scope import FolderScope

        resolved = FolderScope(scope.folders, files=scope.files).resolve_allowed(raw)
        if resolved is None or not scope.allows(str(resolved)):
            return None
        return resolved
    resolved = Path(os.path.realpath(raw))
    return resolved if scope.allows(str(resolved)) else None


def child_args() -> list[str]:
    """The hidden global option limiting a wgsextract subprocess to this
    run's folders; none outside a limited run."""
    scope = _SCOPE.get()
    if scope is None:
        return []
    if scope.files:
        payload: object = {
            "folders": list(scope.folders or ()),
            "files": list(scope.files),
        }
    else:
        payload = list(scope.folders or ())
    return ["--read-scope", json.dumps(payload)]


def from_argument(text: str | None) -> contextlib.AbstractContextManager[None]:
    """The scope ``--read-scope`` names (a JSON list of folders, or an object
    with ``folders`` and exact ``files`` lists); any other value allows nothing."""
    if text is None:
        return contextlib.nullcontext()
    try:
        parsed = json.loads(text)
    except ValueError:
        return limited_to_folders(())
    if isinstance(parsed, list) and all(isinstance(f, str) for f in parsed):
        return limited_to_folders(parsed)
    if isinstance(parsed, dict):
        folders = parsed.get("folders")
        files = parsed.get("files", [])
        if (
            isinstance(folders, list)
            and all(isinstance(f, str) for f in folders)
            and isinstance(files, list)
            and all(isinstance(f, str) for f in files)
        ):
            return limited_to_folders(folders, files=files)
    return limited_to_folders(())

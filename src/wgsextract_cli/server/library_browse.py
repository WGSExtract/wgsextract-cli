"""List one allowed directory at a time without publishing filesystem paths."""

import os
import re
import stat
from pathlib import Path, PureWindowsPath

from .library import _id, _kind, _linked, _visible
from .operations import PathGuard, RequestError
from .transport import BrowseEntry, LibraryBrowse

MAX_BROWSE_ENTRIES = 2_000
_INVALID_PART = re.compile(r"[:\\\x00-\x1f]")


def _denied() -> RequestError:
    return RequestError(403, "path_not_allowed", "This location is not available.")


def _missing() -> RequestError:
    return RequestError(404, "not_found", "This location is no longer available.")


def _valid_part(part: str) -> bool:
    return bool(part and _visible(part) and not _INVALID_PART.search(part)) and (
        os.name != "nt"
        or (not part.endswith((".", " ")) and not PureWindowsPath(part).is_reserved())
    )


def selected_path(guard: PathGuard, root_id: str, relative: str) -> Path:
    root = next((path for path in guard.roots if _id(path) == root_id), None)
    if root is None or not guard.allows(root):
        raise _denied()
    parts = relative.split("/") if relative else []
    path = root
    if len(parts) > 24 or len(relative) > 4096:
        raise _denied()
    for part in parts:
        if not _valid_part(part):
            raise _denied()
        path /= part
        try:
            if _linked(path.lstat()):
                raise _denied()
        except OSError:
            raise _missing() from None
    if not guard.allows(path):
        raise _denied()
    return path


def genome_selection(guard: PathGuard, root_id: str, relative: str) -> Path:
    path = selected_path(guard, root_id, relative)
    try:
        info = path.lstat()
        if stat.S_ISREG(info.st_mode) and not _linked(info) and _kind(path):
            return path
    except OSError:
        raise _missing() from None
    raise RequestError(400, "usage", "Choose a supported genome file.")


def browse(guard: PathGuard, root_id: str, relative: str) -> LibraryBrowse:
    if not root_id:
        if relative:
            raise _denied()
        entries: list[BrowseEntry] = [
            {"root": _id(root), "path": "", "name": root.name or root.anchor, "kind": "directory"}
            for root in guard.roots
            if guard.allows(root)
        ]
        return {"entries": entries, "truncated": False}
    folder = selected_path(guard, root_id, relative)
    entries = []
    truncated = False
    try:
        with os.scandir(folder) as listing:
            for count, item in enumerate(listing):
                if count >= MAX_BROWSE_ENTRIES:
                    truncated = True
                    break
                if not _valid_part(item.name):
                    continue
                path = folder / item.name
                try:
                    if item.is_symlink() or not guard.allows(path):
                        continue
                    info = item.stat(follow_symlinks=False)
                    if _linked(info):
                        continue
                    kind = (
                        "directory"
                        if stat.S_ISDIR(info.st_mode)
                        else _kind(path)
                        if stat.S_ISREG(info.st_mode)
                        else None
                    )
                except OSError:
                    continue
                if kind:
                    entries.append(
                        {
                            "root": root_id,
                            "path": f"{relative}/{item.name}" if relative else item.name,
                            "name": item.name,
                            "kind": kind,
                        }
                    )
    except OSError:
        raise _missing() from None
    entries.sort(key=lambda entry: (entry["kind"] != "directory", entry["name"].casefold()))
    return {"entries": entries, "truncated": truncated}

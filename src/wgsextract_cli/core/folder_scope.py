"""Contain filesystem reads in configured folders."""

from __future__ import annotations

import ntpath
import os
import re
import stat
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Literal

PathRefusal = Literal["nul", "relative", "outside"]


def is_network_path(text: str) -> bool:
    """Whether Windows would reach ``text`` over the network or as a device:
    a UNC (``\\\\host\\share``), ``\\\\?\\`` or ``\\\\.\\`` path, with either slash.
    Opening one sends this user's NTLM credentials to the host, so it is
    refused on every OS before anything touches the filesystem."""
    head = text[:4].replace("/", "\\")
    return (
        head.startswith("\\\\")
        or head == "\\??\\"
        or ntpath.splitdrive(text)[0].startswith("\\\\")
    )


class FolderScope:
    """Allow paths inside the listed folders (both as written and with
    symbolic links resolved), and optionally exact canonical regular files.

    ``pathmod`` is the path flavour (``os.path``); everything before the
    final ``realpath`` is lexical, so a refused path is never opened.
    """

    def __init__(
        self,
        roots: Iterable[str | os.PathLike[str]],
        *,
        files: Iterable[str | os.PathLike[str]] = (),
        pathmod: Any = os.path,
    ) -> None:
        self.pathmod = pathmod
        unique: dict[str, None] = {}
        lexical: dict[str, None] = {}
        for root in roots:
            text = pathmod.expanduser(os.fspath(root))
            unique[pathmod.realpath(text)] = None
            lexical[self._lexical(text)] = None
        self.roots = tuple(Path(r) for r in unique)
        self._real_roots = tuple(unique)
        # A root named through a symbolic link is allowed as written, too.
        self._lexical_roots = tuple({**lexical, **unique})
        exact: dict[str, None] = {}
        for item in files:
            text = pathmod.expanduser(os.fspath(item))
            if (
                "\0" in text
                or is_network_path(text)
                or not pathmod.isabs(text)
                or self._has_parent_component(text)
                or self._has_trailing_sep(text)
            ):
                continue
            exact[self._lexical(text)] = None
        self.files = tuple(exact)
        self._exact_files = frozenset(exact)

    def _lexical(self, text: str) -> str:
        return str(self.pathmod.normpath(self.pathmod.abspath(text)))

    def _has_parent_component(self, text: str) -> bool:
        seps = self.pathmod.sep + (self.pathmod.altsep or "")
        return any(part == ".." for part in re.split(f"[{re.escape(seps)}]", text))

    def _has_trailing_sep(self, text: str) -> bool:
        seps = self.pathmod.sep + (self.pathmod.altsep or "")
        return bool(text) and text[-1] in seps

    def _inside(self, path: str, roots: tuple[str, ...]) -> bool:
        case, sep = self.pathmod.normcase, self.pathmod.sep
        path = case(path)
        for root in map(case, roots):
            if path == root or path.startswith(root.rstrip(sep) + sep):
                return True
        return False

    def allows(self, path: str | os.PathLike[str]) -> bool:
        return self.refusal(path) is None

    def refusal_in_roots(self, path: str | os.PathLike[str]) -> PathRefusal | None:
        """Check lexical and realpath containment in directory ``self.roots`` only."""
        raw = os.fspath(path)
        if "\0" in raw:
            return "nul"
        text = self.pathmod.expanduser(raw)
        if is_network_path(raw) or is_network_path(text):
            return "outside"
        if not self.pathmod.isabs(text):
            return "relative"
        if not self._inside(self._lexical(text), self._lexical_roots):
            return "outside"
        if not self._inside(self.pathmod.realpath(text), self._real_roots):
            return "outside"
        return None

    def _allows_exact_file(self, text: str, exact_files: frozenset[str]) -> bool:
        """Verify ``text`` is an exact allowed canonical regular file (or an
        absent sidecar in a real canonical parent), never a symlink, reparse
        point, directory, parent traversal, or case-variant sibling."""
        if not exact_files or self.pathmod is not os.path:
            return False
        if self._has_parent_component(text) or self._has_trailing_sep(text):
            return False
        normalized = self._lexical(text)
        # Require exact lexical membership before touching the filesystem.
        if normalized not in exact_files:
            return False
        from wgsextract_cli.core.paths import is_reparse_link

        try:
            info = os.lstat(normalized)
        except FileNotFoundError:
            parent = os.path.dirname(normalized)
            name = os.path.basename(normalized)
            if not name or name in (".", ".."):
                return False
            try:
                parent_info = os.lstat(parent)
            except OSError:
                return False
            if is_reparse_link(parent_info) or not stat.S_ISDIR(parent_info.st_mode):
                return False
            real_parent = os.path.realpath(parent)
            if real_parent != parent:
                return False
            return os.path.join(real_parent, name) in exact_files
        except OSError:
            return False
        if is_reparse_link(info) or not stat.S_ISREG(info.st_mode):
            return False
        return os.path.realpath(normalized) == normalized

    def refusal(self, path: str | os.PathLike[str]) -> PathRefusal | None:
        """Check lexical containment before resolving or touching the path."""
        refusal = self.refusal_in_roots(path)
        if refusal != "outside" or not self._exact_files:
            return refusal
        raw = os.fspath(path)
        if "\0" in raw or is_network_path(raw):
            return refusal
        text = self.pathmod.expanduser(raw)
        if is_network_path(text) or not self.pathmod.isabs(text):
            return refusal
        if self._allows_exact_file(text, self._exact_files):
            return None
        return refusal

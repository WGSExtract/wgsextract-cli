"""Contain filesystem reads in configured folders."""

from __future__ import annotations

import ntpath
import os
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
    """Allow paths inside the listed folders, both as written and with
    symbolic links resolved.

    ``pathmod`` is the path flavour (``os.path``); everything before the
    final ``realpath`` is lexical, so a refused path is never opened.
    """

    def __init__(
        self,
        roots: Iterable[str | os.PathLike[str]],
        *,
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

    def _lexical(self, text: str) -> str:
        return str(self.pathmod.normpath(self.pathmod.abspath(text)))

    def _inside(self, path: str, roots: tuple[str, ...]) -> bool:
        case, sep = self.pathmod.normcase, self.pathmod.sep
        path = case(path)
        for root in map(case, roots):
            if path == root or path.startswith(root.rstrip(sep) + sep):
                return True
        return False

    def allows(self, path: str | os.PathLike[str]) -> bool:
        return self.refusal(path) is None

    def refusal(self, path: str | os.PathLike[str]) -> PathRefusal | None:
        """Check lexical containment before resolving or touching the path."""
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

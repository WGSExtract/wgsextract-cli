"""Contain filesystem reads in configured folders."""

from __future__ import annotations

import ntpath
import os
import stat
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Literal

PathRefusal = Literal["nul", "relative", "outside"]


def is_device_path(text: str) -> bool:
    """Whether ``text`` targets a Windows device or NT object namespace
    (``\\\\?\\``, ``\\\\.\\``, ``\\??\\``), with either slash. Always refused,
    even as a configured root."""
    head = text[:4].replace("/", "\\")
    return head in ("\\\\?\\", "\\\\.\\", "\\??\\") or head in (
        "\\\\?",
        "\\\\.",
        "\\??",
    )


def is_unc_share_path(text: str) -> bool:
    """Whether ``text`` is a well-formed UNC/SMB share path (``\\\\server\\share``
    or ``\\\\server\\share\\...``, starting with ``\\\\`` or ``//``).

    Device namespaces (``\\\\?\\``, ``\\\\.\\``, ``\\??\\``), mixed leading
    slashes (``\\/``), empty servers (``\\\\\\server\\share``), and raw
    server-only paths (``\\\\server`` without a share) return ``False``."""
    if not text or "\0" in text or is_device_path(text):
        return False
    if not text.startswith(("\\\\", "//")):
        return False
    norm = text.replace("/", "\\")
    if norm.startswith("\\\\\\"):
        return False
    parts = norm[2:].split("\\")
    if len(parts) < 2:
        return False
    server, share = parts[0], parts[1]
    if not server or server in {".", "..", "?"} or ":" in server:
        return False
    if not share or share in {".", ".."} or ":" in share:
        return False
    return True


def is_network_path(text: str) -> bool:
    """Whether Windows would reach ``text`` over the network or as a device:
    a UNC (``\\\\host\\share``), ``\\\\?\\`` or ``\\\\.\\`` path, with either slash.
    Opening an untrusted one sends this user's NTLM credentials to the host, so
    unconfigured network paths and all device paths are refused on every OS
    before anything touches the filesystem."""
    head = text[:4].replace("/", "\\")
    return (
        head.startswith("\\\\")
        or head == "\\??\\"
        or ntpath.splitdrive(text)[0].startswith("\\\\")
    )


def is_disallowed_root_path(text: str) -> bool:
    """Whether ``text`` must be refused even as an explicitly configured root:
    Windows device namespaces (``\\\\?\\``, ``\\\\.\\``, ``\\??\\``), raw
    server-only UNC paths (``\\\\server``), or malformed network prefixes."""
    if "\0" in text or is_device_path(text):
        return True
    return is_network_path(text) and not is_unc_share_path(text)


def path_in_root(
    path: str | os.PathLike[str],
    root: str | os.PathLike[str],
    *,
    pathmod: Any = os.path,
) -> bool:
    """Whether normalized ``path`` equals or lies strictly inside ``root``."""
    case = pathmod.normcase
    sep = str(pathmod.sep)
    candidate = str(case(pathmod.normpath(os.fspath(path))))
    base = str(case(pathmod.normpath(os.fspath(root))))
    stripped = base.rstrip(sep)
    return (
        candidate == base
        or (bool(stripped) and not stripped.endswith(":") and candidate == stripped)
        or candidate.startswith(stripped + sep)
    )


class FolderScope:
    """Allow paths inside the listed folders, both as written and with
    symbolic links resolved.

    ``pathmod`` is the path flavour (``os.path``); everything before the
    final ``realpath`` is lexical, so a refused path is never opened.
    Explicitly configured UNC/SMB share roots (``\\\\server\\share\\...``) are
    admitted only within their configured root; unconfigured network paths,
    raw server-only paths, and device namespaces are refused without touching
    the filesystem.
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
        unc_roots: dict[str, None] = {}
        for root in roots:
            raw = os.fspath(root)
            if "\0" in raw or is_disallowed_root_path(raw):
                continue
            text = pathmod.expanduser(raw)
            if "\0" in text or is_disallowed_root_path(text):
                continue
            if is_network_path(raw) or is_network_path(text):
                if not is_unc_share_path(text) or not pathmod.isabs(text):
                    continue
                lex = self._lexical(text)
                real = self._realpath(text)
                if real is None or is_disallowed_root_path(real):
                    continue
                unique[real] = None
                lexical[lex] = None
                unc_roots[lex] = None
                if is_unc_share_path(real):
                    unc_roots[real] = None
            else:
                real = self._realpath(text)
                if real is None or is_disallowed_root_path(real):
                    continue
                unique[real] = None
                lexical[self._lexical(text)] = None
        self.roots = tuple(Path(r) for r in unique)
        self._real_roots = tuple(unique)
        # A root named through a symbolic link is allowed as written, too.
        self._lexical_roots = tuple({**lexical, **unique})
        self._unc_roots = tuple(unc_roots)

    def _lexical(self, text: str) -> str:
        return str(self.pathmod.normpath(self.pathmod.abspath(text)))

    def _realpath(self, text: str, *, strict_links: bool = False) -> str | None:
        if self.pathmod is os.path:
            if strict_links:
                try:
                    info = os.lstat(text)
                except OSError:
                    info = None
                if info is not None and stat.S_ISLNK(info.st_mode):
                    # Refuse broken symlinks and symlink loops.
                    try:
                        return os.path.realpath(text, strict=True)
                    except OSError:
                        return None
            try:
                return os.path.realpath(text, strict=os.path.ALLOW_MISSING)
            except OSError:
                return None
        return str(self.pathmod.realpath(text))

    def _inside(self, path: str, roots: tuple[str, ...]) -> bool:
        return any(path_in_root(path, root, pathmod=self.pathmod) for root in roots)

    def allows(self, path: str | os.PathLike[str]) -> bool:
        return self.refusal(path) is None

    def refusal(self, path: str | os.PathLike[str]) -> PathRefusal | None:
        """Check lexical containment before resolving or touching the path."""
        raw = os.fspath(path)
        if "\0" in raw:
            return "nul"
        if is_device_path(raw):
            return "outside"
        text = self.pathmod.expanduser(raw)
        if "\0" in text or is_device_path(text):
            return "outside"
        if is_network_path(raw) or is_network_path(text):
            if (
                not self._unc_roots
                or (is_network_path(raw) and not is_unc_share_path(raw))
                or not is_unc_share_path(text)
                or not self.pathmod.isabs(text)
            ):
                return "outside"
            if not self._inside(self._lexical(text), self._unc_roots):
                return "outside"
        elif not self.pathmod.isabs(text):
            return "relative"
        elif not self._inside(self._lexical(text), self._lexical_roots):
            return "outside"
        real = self._realpath(text, strict_links=True)
        if real is None or is_device_path(real):
            return "outside"
        if is_network_path(real) and (
            not self._unc_roots
            or not is_unc_share_path(real)
            or not self._inside(real, self._unc_roots)
        ):
            return "outside"
        if not self._inside(real, self._real_roots):
            return "outside"
        return None

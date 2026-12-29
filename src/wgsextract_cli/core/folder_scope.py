"""Contain filesystem reads in configured folders."""

from __future__ import annotations

import errno
import ntpath
import os
import re
import stat
import sys
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal

from wgsextract_cli.core.paths import is_reparse_link

if sys.platform == "win32":
    from wgsextract_cli.core.windows_no_reparse import (
        on_local_drive,
        verify_windows_anchored_dir,
    )

PathRefusal = Literal["nul", "relative", "outside"]
MAX_SYMLINK_HOPS = 40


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


def _split_authority_and_tail(
    path: str | os.PathLike[str], pathmod: Any
) -> tuple[str, str, str]:
    """Return ``(folded_authority, normalized_tail, sep)`` for ``path``."""
    sep = str(pathmod.sep)
    norm = str(pathmod.normpath(os.fspath(path)))
    drive, tail = pathmod.splitdrive(norm)
    authority = str(pathmod.normcase(drive))
    return authority, str(tail), sep


def path_in_root(
    path: str | os.PathLike[str],
    root: str | os.PathLike[str],
    *,
    pathmod: Any = os.path,
    fold_tail: bool = False,
) -> bool:
    """Whether normalized ``path`` equals or lies strictly inside ``root``.

    Windows drive letters and UNC share authorities (``\\\\server\\share``)
    are compared case-insensitively per Windows rules. Path components after
    the authority are compared exact-case by default so distinct case-sensitive
    siblings (such as ``Data`` vs ``data``) cannot cross authorization
    boundaries; pass ``fold_tail=True`` only for pre-resolution lexical checks.
    """
    cand_auth, cand_tail, sep = _split_authority_and_tail(path, pathmod)
    base_auth, base_tail, _ = _split_authority_and_tail(root, pathmod)
    if cand_auth != base_auth:
        return False
    if fold_tail:
        cand_tail = str(pathmod.normcase(cand_tail))
        base_tail = str(pathmod.normcase(base_tail))
    stripped = base_tail.rstrip(sep)
    if not stripped:
        if is_unc_share_path(base_auth):
            return cand_tail == "" or cand_tail == sep or cand_tail.startswith(sep)
        return cand_tail == sep or cand_tail.startswith(sep)
    return cand_tail == stripped or cand_tail.startswith(stripped + sep)


def _relative_parts_from_root(
    path: str | os.PathLike[str],
    root: str | os.PathLike[str],
    *,
    pathmod: Any = os.path,
    fold_tail: bool = False,
) -> tuple[str, ...] | None:
    """Return relative components of ``path`` under ``root``, or None if outside."""
    if not path_in_root(path, root, pathmod=pathmod, fold_tail=fold_tail):
        return None
    _, cand_tail, sep = _split_authority_and_tail(path, pathmod)
    _, base_tail, _ = _split_authority_and_tail(root, pathmod)
    stripped = base_tail.rstrip(sep)
    suffix = cand_tail[len(stripped) :].lstrip(sep)
    if not suffix:
        return ()
    parts = tuple(part for part in suffix.split(sep) if part and part != ".")
    if any(part == ".." for part in parts):
        return None
    return parts


def normalize_windows_readlink_target(raw_target: str) -> str:
    """Strip Windows ``\\\\?\\`` extended-length prefixes returned by ``os.readlink``.

    Only rewrites regular drive paths (``\\\\?\\C:\\...`` -> ``C:\\...``) and
    extended UNC paths (``\\\\?\\UNC\\server\\share\\...`` -> ``\\\\server\\share\\...``);
    NT device paths such as ``\\\\.\\...``, ``\\\\?\\Volume{...}``, and
    ``\\\\?\\GLOBALROOT\\...`` are returned unchanged so ``is_device_path`` rejects them.
    """
    if not raw_target.startswith("\\\\?\\"):
        return raw_target
    rest = raw_target[4:]
    if len(rest) >= 4 and rest[:4].upper() == "UNC\\":
        unc_tail = rest[4:]
        if "\\" in unc_tail and not unc_tail.startswith("\\"):
            return "\\\\" + unc_tail
    elif (
        len(rest) >= 3
        and rest[0].isascii()
        and rest[0].isalpha()
        and rest[1] == ":"
        and rest[2] == "\\"
    ):
        return rest
    return raw_target


def authorize_link_hop(
    raw_target: str,
    root: str | os.PathLike[str],
    parent_parts: tuple[str, ...],
    *,
    pathmod: Any = os.path,
) -> tuple[str, ...] | None:
    """Lexically authorize a symlink target against ``root`` before any I/O.

    Returns the next relative component tuple under ``root``, or ``None`` if
    the hop targets a device path, an unconfigured network/UNC host, a foreign
    drive, or any location outside ``root``.
    """
    if not raw_target or "\0" in raw_target or is_device_path(raw_target):
        return None
    root_text = os.fspath(root)
    if is_network_path(raw_target):
        if not is_unc_share_path(root_text) or not is_unc_share_path(raw_target):
            return None
        return _relative_parts_from_root(
            raw_target, root_text, pathmod=pathmod, fold_tail=False
        )
    nt_drive = ntpath.splitdrive(raw_target)[0]
    if pathmod.isabs(raw_target) or raw_target.startswith(("/", "\\")) or nt_drive:
        return _relative_parts_from_root(
            raw_target, root_text, pathmod=pathmod, fold_tail=False
        )
    sep = str(pathmod.sep)
    normalized = raw_target.replace("/", sep) if sep == "\\" else raw_target
    stack = list(parent_parts)
    for segment in normalized.split(sep):
        if not segment or segment == ".":
            continue
        if segment == "..":
            if not stack:
                return None
            stack.pop()
        else:
            stack.append(segment)
    return tuple(stack)


def supports_safe_dir_fd_links() -> bool:
    """Whether this OS supports no-follow ``dir_fd`` directory walks and ``readlink``."""
    return (
        sys.platform != "win32"
        and os.open in os.supports_dir_fd
        and os.readlink in os.supports_dir_fd
        and hasattr(os, "O_DIRECTORY")
        and hasattr(os, "O_NOFOLLOW")
    )


def _dir_search_flag() -> int:
    return getattr(
        os,
        "O_SEARCH",
        0x40100000 if sys.platform == "darwin" else getattr(os, "O_PATH", os.O_RDONLY),
    )


def open_anchored_root_fd(root: Path, *, allow_missing: bool = False) -> int | None:
    """Open ``root`` by walking from the filesystem anchor with ``O_NOFOLLOW``.

    Fails with ``OSError`` if ``root`` or any existing ancestor has been
    replaced by a symbolic link or non-directory. Returns ``None`` only when
    ``allow_missing=True`` and ``root`` (or a trailing component) does not yet
    exist while every existing ancestor is verified non-link.
    """
    if sys.platform == "win32" or not supports_safe_dir_fd_links():
        raise OSError(errno.ENOSYS, "dir_fd no-follow walks are unavailable", str(root))
    if not root.is_absolute() or is_disallowed_root_path(str(root)):
        raise OSError(errno.EINVAL, "Invalid root path", str(root))
    flags = os.O_DIRECTORY | os.O_NOFOLLOW
    search = _dir_search_flag()
    names = root.parts[1:]
    descriptor = os.open(root.anchor, flags | (search if names else os.O_RDONLY))
    try:
        for index, name in enumerate(names, start=1):
            access = os.O_RDONLY if index == len(names) else search
            try:
                child = os.open(name, flags | access, dir_fd=descriptor)
            except FileNotFoundError:
                if allow_missing:
                    os.close(descriptor)
                    return None
                raise
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _walk_hops_in_root_fd(
    root: Path,
    root_fd: int,
    initial_parts: tuple[str, ...],
    *,
    allow_missing: bool = False,
    from_link: bool = False,
) -> tuple[list[int], tuple[str, ...], os.stat_result | None]:
    """Walk ``initial_parts`` under pinned ``root_fd``, authorizing every link hop.

    Returns ``(owned_dir_fds, resolved_parts, final_info)``. ``owned_dir_fds``
    holds the open directory descriptors ABOVE ``root_fd`` (so the caller never
    closes ``root_fd`` via this list; the deepest parent directory descriptor
    is ``owned_dir_fds[-1]`` if non-empty else ``root_fd``). ``final_info`` is
    ``None`` only when ``allow_missing=True`` and a non-link trailing segment
    does not yet exist.
    """
    if sys.platform == "win32":
        raise OSError(errno.ENOSYS, "dir_fd no-follow walks are unavailable", str(root))
    flags = os.O_DIRECTORY | os.O_NOFOLLOW
    search = _dir_search_flag()
    remaining: list[tuple[str, bool]] = [(part, from_link) for part in initial_parts]
    owned_fds: list[int] = []
    cur_parts: list[str] = []
    hops = 0

    def _reset_to_root() -> None:
        while owned_fds:
            os.close(owned_fds.pop())
        cur_parts.clear()

    try:
        while remaining:
            part, via_link = remaining.pop(0)
            if not part or part == ".":
                continue
            if part == "..":
                if not cur_parts:
                    raise OSError(errno.ELOOP, "Path escapes approved root", str(root))
                cur_parts.pop()
                os.close(owned_fds.pop())
                continue
            parent_fd = owned_fds[-1] if owned_fds else root_fd
            try:
                info = os.stat(part, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                if via_link:
                    raise OSError(
                        errno.ELOOP, "Broken symbolic link inside root", part
                    ) from None
                if not allow_missing:
                    raise
                # Verify remaining non-existent components stay lexically inside root.
                tail = authorize_link_hop(
                    "/".join([part, *(p for p, _ in remaining)]),
                    root,
                    tuple(cur_parts),
                )
                if tail is None:
                    raise OSError(
                        errno.ELOOP, "Path escapes approved root", part
                    ) from None
                return owned_fds, tail, None
            if stat.S_ISLNK(info.st_mode):
                hops += 1
                if hops > MAX_SYMLINK_HOPS:
                    raise OSError(errno.ELOOP, "Too many symbolic link hops", part)
                raw_target = os.readlink(part, dir_fd=parent_fd)
                next_parts = authorize_link_hop(raw_target, root, tuple(cur_parts))
                if next_parts is None:
                    raise OSError(
                        errno.ELOOP,
                        "Symbolic link target is outside approved root",
                        part,
                    )
                _reset_to_root()
                remaining = [(p, True) for p in next_parts] + remaining
                continue
            if remaining:
                if not stat.S_ISDIR(info.st_mode):
                    raise OSError(errno.ENOTDIR, "Not a directory", part)
                child = os.open(part, flags | search, dir_fd=parent_fd)
                owned_fds.append(child)
                cur_parts.append(part)
            else:
                return owned_fds, (*cur_parts, part), info
        return owned_fds, tuple(cur_parts), os.fstat(root_fd)
    except BaseException:
        _reset_to_root()
        raise


@contextmanager
def open_resolved_dir_in_root(
    root: Path, parts: tuple[str, ...]
) -> Iterator[tuple[int, tuple[str, ...], frozenset[tuple[int, int]]]]:
    """Open directory ``parts`` under anchored ``root`` via ``dir_fd`` with cycle checks.

    Authorizes every intra-root symlink hop lexically before touching any target
    and yields ``(dir_fd, resolved_parts, visited_dir_ids)`` with ``dir_fd``
    already open and pinned.
    """
    if sys.platform == "win32":
        raise OSError(errno.ENOSYS, "dir_fd no-follow walks are unavailable", str(root))
    root_fd = open_anchored_root_fd(root, allow_missing=False)
    assert root_fd is not None
    try:
        root_stat = os.fstat(root_fd)
        visited: set[tuple[int, int]] = {(root_stat.st_dev, root_stat.st_ino)}
        cur_fd = os.dup(root_fd)
    except BaseException:
        os.close(root_fd)
        raise
    cur_parts: tuple[str, ...] = ()
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        for part in parts:
            info = os.stat(part, dir_fd=cur_fd, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                raw_target = os.readlink(part, dir_fd=cur_fd)
                next_parts = authorize_link_hop(raw_target, root, cur_parts)
                if next_parts is None:
                    raise OSError(
                        errno.ELOOP,
                        "Symbolic link target is outside approved root",
                        part,
                    )
                owned, resolved_parts, target_info = _walk_hops_in_root_fd(
                    root, root_fd, next_parts, allow_missing=False, from_link=True
                )
                try:
                    if target_info is None or not stat.S_ISDIR(target_info.st_mode):
                        raise OSError(errno.ENOTDIR, "Link target is not a directory")
                    if resolved_parts:
                        parent_fd = owned[-1] if owned else root_fd
                        next_fd = os.open(resolved_parts[-1], flags, dir_fd=parent_fd)
                    else:
                        next_fd = os.dup(root_fd)
                finally:
                    while owned:
                        os.close(owned.pop())
                try:
                    next_stat = os.fstat(next_fd)
                    dir_id = (next_stat.st_dev, next_stat.st_ino)
                    if dir_id in visited:
                        raise OSError(
                            errno.ELOOP, "Directory symlink cycle detected", part
                        )
                    visited.add(dir_id)
                except BaseException:
                    os.close(next_fd)
                    raise
                os.close(cur_fd)
                cur_fd = next_fd
                cur_parts = resolved_parts
            else:
                if not stat.S_ISDIR(info.st_mode):
                    raise OSError(errno.ENOTDIR, "Not a directory", part)
                next_fd = os.open(part, flags, dir_fd=cur_fd)
                try:
                    next_stat = os.fstat(next_fd)
                    visited.add((next_stat.st_dev, next_stat.st_ino))
                except BaseException:
                    os.close(next_fd)
                    raise
                os.close(cur_fd)
                cur_fd = next_fd
                cur_parts = (*cur_parts, part)
        yield cur_fd, cur_parts, frozenset(visited)
    finally:
        try:
            os.close(cur_fd)
        finally:
            os.close(root_fd)


@contextmanager
def open_resolved_leaf_in_root(
    root: Path,
    parent_fd: int,
    parent_parts: tuple[str, ...],
    leaf_name: str,
) -> Iterator[tuple[int, tuple[str, ...], os.stat_result]]:
    """Resolve ``leaf_name`` inside pinned ``parent_fd`` without probing outside ``root``.

    For non-links, yields ``(parent_fd, (*parent_parts, leaf_name), info)``
    directly. For intra-root symlinks, inspects ``os.readlink(leaf_name, dir_fd=parent_fd)``,
    authorizes every hop lexically before any I/O, and yields the pinned
    ``(target_parent_fd, target_parts, target_info)`` ready for ``O_NOFOLLOW`` opens.
    """
    info = os.stat(leaf_name, dir_fd=parent_fd, follow_symlinks=False)
    if not stat.S_ISLNK(info.st_mode):
        yield parent_fd, (*parent_parts, leaf_name), info
        return
    raw_target = os.readlink(leaf_name, dir_fd=parent_fd)
    next_parts = authorize_link_hop(raw_target, root, parent_parts)
    if next_parts is None:
        raise OSError(
            errno.ELOOP,
            "Symbolic link target is outside approved root",
            leaf_name,
        )
    root_fd = open_anchored_root_fd(root, allow_missing=False)
    assert root_fd is not None
    owned: list[int] = []
    try:
        owned, resolved_parts, target_info = _walk_hops_in_root_fd(
            root, root_fd, next_parts, allow_missing=False, from_link=True
        )
        assert target_info is not None
        target_parent_fd = owned[-1] if owned else root_fd
        yield target_parent_fd, resolved_parts, target_info
    finally:
        try:
            while owned:
                os.close(owned.pop())
        finally:
            os.close(root_fd)


def _verify_unc_prefixes_no_links(root: Path, *, allow_missing: bool = False) -> bool:
    """Verify no existing component from a UNC share root to ``root`` is a link."""
    drive, tail = ntpath.splitdrive(str(root))
    if not drive:
        return False
    current = Path(drive + ntpath.sep)
    for part in (p for p in tail.split(ntpath.sep) if p and p != "."):
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            return allow_missing
        except OSError:
            return False
        if is_reparse_link(info) or not stat.S_ISDIR(info.st_mode):
            return False
    return True


def _authorize_hop_across_roots(
    raw_target: str,
    current_root: Path,
    parent_parts: tuple[str, ...],
    allowed_roots: tuple[Path, ...],
) -> tuple[Path, tuple[str, ...]] | None:
    """Authorize a symlink hop lexically against ``current_root`` or any root in ``allowed_roots``."""
    in_current = authorize_link_hop(raw_target, current_root, parent_parts)
    if in_current is not None:
        return current_root, in_current
    if (
        not raw_target
        or "\0" in raw_target
        or is_device_path(raw_target)
        or len(allowed_roots) <= 1
    ):
        return None
    if os.path.isabs(raw_target) or is_network_path(raw_target):
        lexical_target = raw_target
    else:
        lexical_target = os.path.normpath(
            os.path.join(str(current_root), *parent_parts, raw_target)
        )
    best: tuple[Path, tuple[str, ...]] | None = None
    for candidate_root in allowed_roots:
        if candidate_root == current_root:
            continue
        if is_network_path(lexical_target) and not is_unc_share_path(
            str(candidate_root)
        ):
            continue
        rel = _relative_parts_from_root(
            lexical_target, candidate_root, pathmod=os.path, fold_tail=False
        )
        if rel is None:
            continue
        if best is None or len(str(candidate_root)) > len(str(best[0])):
            best = (candidate_root, rel)
    return best


def _verify_anchored_entry_posix(root: Path, *, allow_missing: bool = False) -> bool:
    """Verify ``root`` (directory OR single regular file root) has no link on it or any ancestor."""
    try:
        fd = open_anchored_root_fd(root, allow_missing=allow_missing)
    except OSError as error:
        if error.errno != errno.ENOTDIR:
            return False
        # ``root`` may be a configured single-file root (e.g. a catalogued file).
        if not root.parts[1:]:
            return False
        try:
            parent_fd = open_anchored_root_fd(root.parent, allow_missing=False)
        except OSError:
            return False
        assert parent_fd is not None
        try:
            info = os.stat(root.name, dir_fd=parent_fd, follow_symlinks=False)
            return not stat.S_ISLNK(info.st_mode)
        except FileNotFoundError:
            return allow_missing
        except OSError:
            return False
        finally:
            os.close(parent_fd)
    if fd is not None:
        os.close(fd)
    return True


def _verified_cloud_reparse_in_dir(
    parent_dir: str, name: str, info: os.stat_result
) -> bool:
    """Confirm a zero-tag Windows reparse point via DirEntry.stat when lstat zeroes it."""
    if stat.S_ISLNK(info.st_mode) or not (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        and getattr(info, "st_reparse_tag", 0) == 0
    ):
        return False
    target = name.casefold() if os.name == "nt" else name
    try:
        with os.scandir(parent_dir) as listing:
            for item in listing:
                entry_name = item.name.casefold() if os.name == "nt" else item.name
                if entry_name == target:
                    entry_info = item.stat(follow_symlinks=False)
                    return bool(
                        getattr(entry_info, "st_file_attributes", 0)
                        & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    ) and not is_reparse_link(entry_info)
    except OSError:
        return False
    return False


def _verify_anchored_entry_windows(
    root: Path, *, allow_missing: bool = False, allow_file: bool = False
) -> bool:
    """Verify ``root`` (dir or single regular file) has no link on it or any ancestor."""
    if sys.platform != "win32":
        return True
    if os.name != "nt":
        return True
    if is_unc_share_path(str(root)):
        if _verify_unc_prefixes_no_links(root, allow_missing=allow_missing):
            return True
        if not allow_file or not root.parts[1:]:
            return False
        if not _verify_unc_prefixes_no_links(root.parent, allow_missing=False):
            return False
        try:
            info = root.lstat()
        except FileNotFoundError:
            return allow_missing
        except OSError:
            return False
        return not is_reparse_link(info) or _verified_cloud_reparse_in_dir(
            str(root.parent), root.name, info
        )
    if sys.platform == "win32":
        if not on_local_drive(root):
            return False
        try:
            verify_windows_anchored_dir(root, allow_missing=allow_missing)
            return True
        except OSError:
            if not allow_file:
                return False
            try:
                verify_windows_anchored_dir(root.parent, allow_missing=False)
                info = root.lstat()
            except (OSError, ValueError):
                return False
            return not is_reparse_link(info) or _verified_cloud_reparse_in_dir(
                str(root.parent), root.name, info
            )
        except ValueError:
            return False
    return True


def resolve_path_in_root(
    root: Path,
    parts: tuple[str, ...],
    *,
    allow_missing: bool = False,
    allowed_roots: tuple[Path, ...] | None = None,
) -> Path | None:
    """Safely resolve ``parts`` under anchored ``root`` without probing outside links.

    On POSIX (with ``dir_fd`` ``O_NOFOLLOW`` + ``readlink``) and Windows (via
    anchored ``verify_windows_anchored_dir`` + ``os.readlink``), follows
    intra-root symlinks hop-by-hop with lexical authorization before any target
    I/O, never calls ``realpath`` on untrusted links, and fails closed if
    ``root`` or any ancestor has been replaced by a link.
    """
    roots = allowed_roots if allowed_roots is not None else (root,)
    if sys.platform != "win32" and supports_safe_dir_fd_links():
        if not parts:
            return (
                root
                if _verify_anchored_entry_posix(root, allow_missing=allow_missing)
                else None
            )
        current_root = root
        root_prefix = os.path.normpath(str(current_root))
        sep_prefix = (
            root_prefix if root_prefix.endswith(os.sep) else root_prefix + os.sep
        )
        remaining: list[tuple[str, bool]] = [(part, False) for part in parts]
        hops = 0
        flags = os.O_DIRECTORY | os.O_NOFOLLOW
        search = _dir_search_flag()
        root_fd: int | None = None
        owned_fds: list[int] = []
        cur_parts: list[str] = []

        def _close_all() -> None:
            nonlocal root_fd
            while owned_fds:
                os.close(owned_fds.pop())
            cur_parts.clear()
            if root_fd is not None:
                os.close(root_fd)
                root_fd = None

        try:
            root_fd = open_anchored_root_fd(current_root, allow_missing=allow_missing)
            if root_fd is None:
                checked = authorize_link_hop("/".join(parts), current_root, ())
                return current_root.joinpath(*checked) if checked is not None else None
            while remaining:
                part, via_link = remaining.pop(0)
                if not part or part == ".":
                    continue
                if part == "..":
                    if not cur_parts:
                        return None
                    cur_parts.pop()
                    os.close(owned_fds.pop())
                    continue
                if os.sep in part or (os.altsep is not None and os.altsep in part):
                    return None
                candidate = os.path.normpath(
                    os.path.join(root_prefix, *cur_parts, part)
                )
                if not candidate.startswith(sep_prefix):
                    return None
                safe_part = os.path.basename(candidate)
                if not safe_part or safe_part in {".", ".."}:
                    return None
                parent_fd = owned_fds[-1] if owned_fds else root_fd
                try:
                    info = os.stat(safe_part, dir_fd=parent_fd, follow_symlinks=False)
                except FileNotFoundError:
                    if via_link or not allow_missing:
                        return None
                    tail = authorize_link_hop(
                        "/".join([safe_part, *(p for p, _ in remaining)]),
                        current_root,
                        tuple(cur_parts),
                    )
                    return current_root.joinpath(*tail) if tail is not None else None
                if stat.S_ISLNK(info.st_mode):
                    hops += 1
                    if hops > MAX_SYMLINK_HOPS:
                        return None
                    raw_target = os.readlink(safe_part, dir_fd=parent_fd)
                    hop = _authorize_hop_across_roots(
                        raw_target, current_root, tuple(cur_parts), roots
                    )
                    if hop is None:
                        return None
                    next_root, next_parts = hop
                    if not next_parts and not remaining:
                        if not _verify_anchored_entry_posix(
                            next_root, allow_missing=False
                        ):
                            return None
                        return next_root
                    while owned_fds:
                        os.close(owned_fds.pop())
                    cur_parts.clear()
                    if next_root != current_root:
                        os.close(root_fd)
                        root_fd = None
                        current_root = next_root
                        root_prefix = os.path.normpath(str(current_root))
                        sep_prefix = (
                            root_prefix
                            if root_prefix.endswith(os.sep)
                            else root_prefix + os.sep
                        )
                        root_fd = open_anchored_root_fd(
                            current_root, allow_missing=False
                        )
                        assert root_fd is not None
                    remaining = [(p, True) for p in next_parts] + remaining
                    continue
                if remaining:
                    if not stat.S_ISDIR(info.st_mode):
                        return None
                    child = os.open(safe_part, flags | search, dir_fd=parent_fd)
                    owned_fds.append(child)
                    cur_parts.append(safe_part)
                else:
                    return current_root.joinpath(*cur_parts, safe_part)
            return current_root.joinpath(*cur_parts)
        except OSError:
            return None
        finally:
            _close_all()

    # Windows / fallback: anchor-verify root and authorize every symlink hop
    # lexically via os.readlink() before touching any target (never call realpath).
    if not parts:
        return (
            root
            if _verify_anchored_entry_windows(
                root, allow_missing=allow_missing, allow_file=True
            )
            else None
        )
    current_root = root
    if not _verify_anchored_entry_windows(
        current_root, allow_missing=allow_missing, allow_file=False
    ):
        return None
    remaining_win: list[tuple[str, bool]] = [(part, False) for part in parts]
    cur_parts_win: list[str] = []
    hops_win = 0
    root_prefix = os.path.normpath(str(current_root))
    sep_prefix = root_prefix if root_prefix.endswith(os.sep) else root_prefix + os.sep
    while remaining_win:
        part, via_link = remaining_win.pop(0)
        if not part or part == ".":
            continue
        if part == "..":
            if not cur_parts_win:
                return None
            cur_parts_win.pop()
            continue
        if (
            os.sep in part
            or (os.altsep is not None and os.altsep in part)
            or (os.name == "nt" and ":" in part)
        ):
            return None
        candidate = os.path.normpath(os.path.join(root_prefix, *cur_parts_win, part))
        if not candidate.startswith(sep_prefix):
            return None
        safe_part = os.path.basename(candidate)
        if not safe_part or safe_part in {".", ".."}:
            return None
        candidate_path = Path(candidate)
        try:
            info = candidate_path.lstat()
        except FileNotFoundError:
            if via_link or not allow_missing:
                return None
            tail = authorize_link_hop(
                os.sep.join([safe_part, *(p for p, _ in remaining_win)]),
                current_root,
                tuple(cur_parts_win),
            )
            return current_root.joinpath(*tail) if tail is not None else None
        except OSError:
            return None
        if is_reparse_link(info):
            if _verified_cloud_reparse_in_dir(
                os.path.dirname(candidate), safe_part, info
            ):
                if remaining_win:
                    if not stat.S_ISDIR(info.st_mode):
                        return None
                    cur_parts_win.append(safe_part)
                    continue
                return candidate_path
            hops_win += 1
            if hops_win > MAX_SYMLINK_HOPS:
                return None
            try:
                raw_target = normalize_windows_readlink_target(os.readlink(candidate))
            except OSError:
                return None
            hop = _authorize_hop_across_roots(
                raw_target, current_root, tuple(cur_parts_win), roots
            )
            if hop is None:
                return None
            next_root, next_parts = hop
            if not next_parts and not remaining_win:
                if not _verify_anchored_entry_windows(
                    next_root, allow_missing=False, allow_file=True
                ):
                    return None
                return next_root
            cur_parts_win.clear()
            if next_root != current_root:
                if not _verify_anchored_entry_windows(
                    next_root, allow_missing=False, allow_file=False
                ):
                    return None
                current_root = next_root
                root_prefix = os.path.normpath(str(current_root))
                sep_prefix = (
                    root_prefix
                    if root_prefix.endswith(os.sep)
                    else root_prefix + os.sep
                )
            remaining_win = [(p, True) for p in next_parts] + remaining_win
            continue
        if remaining_win:
            if not stat.S_ISDIR(info.st_mode):
                return None
            cur_parts_win.append(safe_part)
        else:
            return candidate_path
    return current_root.joinpath(*cur_parts_win)


class FolderScope:
    """Allow paths inside the listed folders (both as written and with
    symbolic links resolved), and optionally exact canonical regular files.

    ``pathmod`` is the path flavour (``os.path``); everything before resolution
    is lexical, so a refused path is never opened. Explicitly configured
    UNC/SMB share roots (``\\\\server\\share\\...``) are admitted only within
    their configured root; unconfigured network paths, raw server-only paths,
    and device namespaces are refused without touching the filesystem.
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
        lexical_to_real: dict[str, str] = {}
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
                real = self._startup_realpath(text)
                if real is None or is_disallowed_root_path(real):
                    continue
                unique[real] = None
                lexical_to_real.setdefault(lex, real)
                lexical_to_real[real] = real
                unc_roots[lex] = None
                if is_unc_share_path(real):
                    unc_roots[real] = None
            else:
                lex = self._lexical(text)
                real = self._startup_realpath(text)
                if real is None or is_disallowed_root_path(real):
                    continue
                unique[real] = None
                lexical_to_real.setdefault(lex, real)
                lexical_to_real[real] = real
        self.roots = tuple(Path(r) for r in unique)
        self._real_roots = tuple(unique)
        # A root named through a symbolic link is allowed as written, too.
        self._lexical_to_real = lexical_to_real
        self._lexical_roots = tuple(lexical_to_real)
        self._unc_roots = tuple(unc_roots)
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

    def _startup_realpath(self, text: str) -> str | None:
        if self.pathmod is os.path:
            try:
                return os.path.realpath(text, strict=os.path.ALLOW_MISSING)
            except OSError:
                return None
        return str(self.pathmod.realpath(text))

    def _is_nt_flavour(self) -> bool:
        return bool(self.pathmod.normcase("A") == "a")

    def _match_lexical_root(
        self, lex_path: str, roots: tuple[str, ...]
    ) -> tuple[str, tuple[str, ...]] | None:
        """Return ``(matched_root, relative_parts)`` for the deepest matching root."""
        fold_tail = self._is_nt_flavour()
        best: tuple[str, tuple[str, ...]] | None = None
        for root in roots:
            rel = _relative_parts_from_root(
                lex_path, root, pathmod=self.pathmod, fold_tail=fold_tail
            )
            if rel is None:
                continue
            if best is None or len(root) > len(best[0]):
                best = (root, rel)
        return best

    def _inside(
        self, path: str, roots: tuple[str, ...], *, fold_tail: bool = False
    ) -> bool:
        return any(
            path_in_root(path, root, pathmod=self.pathmod, fold_tail=fold_tail)
            for root in roots
        )

    def _verify_windows_prefix_identity(
        self, lex_path: str, matched_lex: str, real_root: str
    ) -> bool:
        """When Windows input casing differs from ``matched_lex``, verify same object."""
        if path_in_root(lex_path, matched_lex, pathmod=os.path, fold_tail=False):
            return True
        # Walk from matched_lex's anchored drive using only os.scandir entry names so
        # no caller-supplied path string flows into filesystem identity calls.
        cand_drive, cand_tail = os.path.splitdrive(lex_path)
        base_drive, base_tail = os.path.splitdrive(matched_lex)
        if cand_drive.casefold() != base_drive.casefold():
            return False
        sep = os.path.sep
        base_parts = [p for p in base_tail.strip(sep).split(sep) if p]
        cand_parts = [p for p in cand_tail.strip(sep).split(sep) if p]
        if len(cand_parts) < len(base_parts):
            return False
        cur = base_drive + sep
        try:
            for supplied_seg, matched_seg in zip(
                cand_parts[: len(base_parts)], base_parts, strict=True
            ):
                if supplied_seg.casefold() != matched_seg.casefold():
                    return False
                picked: str | None = None
                folded_matches: list[str] = []
                with os.scandir(cur) as listing:
                    for entry in listing:
                        if entry.name == supplied_seg:
                            picked = entry.name
                            break
                        if entry.name.casefold() == matched_seg.casefold():
                            folded_matches.append(entry.name)
                if picked is None:
                    if len(folded_matches) != 1:
                        return False
                    picked = folded_matches[0]
                cur = os.path.join(cur, picked)
            if not os.path.samefile(cur, real_root):
                return False
            resolved_prefix = os.path.realpath(cur, strict=True)
        except OSError:
            return False
        return path_in_root(resolved_prefix, real_root, pathmod=os.path)

    def allows(self, path: str | os.PathLike[str]) -> bool:
        return self.refusal(path) is None

    def _resolve_in_roots(
        self, path: str | os.PathLike[str]
    ) -> tuple[PathRefusal | None, Path | None]:
        """Check lexical and realpath containment in directory ``self.roots`` only,
        returning ``(None, resolved_path)`` when allowed."""
        raw = os.fspath(path)
        if "\0" in raw:
            return "nul", None
        if is_device_path(raw):
            return "outside", None
        text = self.pathmod.expanduser(raw)
        if "\0" in text or is_device_path(text):
            return "outside", None
        is_net = is_network_path(raw) or is_network_path(text)
        if is_net:
            if (
                not self._unc_roots
                or (is_network_path(raw) and not is_unc_share_path(raw))
                or not is_unc_share_path(text)
                or not self.pathmod.isabs(text)
            ):
                return "outside", None
            lex = self._lexical(text)
            matched = self._match_lexical_root(lex, self._unc_roots)
        elif not self.pathmod.isabs(text):
            return "relative", None
        else:
            lex = self._lexical(text)
            matched = self._match_lexical_root(lex, self._lexical_roots)
        if matched is None:
            return "outside", None
        matched_lex, rel_parts = matched
        real_root = self._lexical_to_real[matched_lex]

        if self.pathmod is not os.path:
            real = str(self.pathmod.realpath(text))
            if is_device_path(real):
                return "outside", None
            fold_mock = self._is_nt_flavour()
            if is_network_path(real) and (
                not self._unc_roots
                or not is_unc_share_path(real)
                or not self._inside(real, self._unc_roots, fold_tail=fold_mock)
            ):
                return "outside", None
            if not self._inside(real, self._real_roots, fold_tail=fold_mock):
                return "outside", None
            return None, Path(real)

        if sys.platform == "win32" and not self._verify_windows_prefix_identity(
            lex, matched_lex, real_root
        ):
            return "outside", None
        if matched_lex != real_root:
            try:
                current_lex_target = os.path.realpath(
                    matched_lex, strict=os.path.ALLOW_MISSING
                )
            except OSError:
                return "outside", None
            if not path_in_root(
                current_lex_target, real_root, pathmod=os.path
            ) or not path_in_root(real_root, current_lex_target, pathmod=os.path):
                return "outside", None

        resolved = resolve_path_in_root(
            Path(real_root),
            rel_parts,
            allow_missing=True,
            allowed_roots=self.roots,
        )
        if resolved is None:
            return "outside", None
        real = str(resolved)
        if is_device_path(real):
            return "outside", None
        if is_network_path(real) and (
            not self._unc_roots
            or not is_unc_share_path(real)
            or not self._inside(real, self._unc_roots, fold_tail=False)
        ):
            return "outside", None
        if not self._inside(real, self._real_roots, fold_tail=False):
            return "outside", None
        return None, resolved

    def refusal_in_roots(self, path: str | os.PathLike[str]) -> PathRefusal | None:
        """Check lexical and realpath containment in directory ``self.roots`` only."""
        refusal, _ = self._resolve_in_roots(path)
        return refusal

    def resolve_allowed(self, path: str | os.PathLike[str]) -> Path | None:
        """Resolve ``path`` strictly inside authorized roots (or exact allowed
        files), returning ``None`` without touching out-of-scope paths."""
        refusal, resolved = self._resolve_in_roots(path)
        if refusal is None and resolved is not None:
            return resolved
        if refusal != "outside" or not self._exact_files:
            return None
        raw = os.fspath(path)
        if "\0" in raw or is_network_path(raw):
            return None
        text = self.pathmod.expanduser(raw)
        if is_network_path(text) or not self.pathmod.isabs(text):
            return None
        if self._allows_exact_file(text, self._exact_files):
            return Path(os.path.normpath(os.path.abspath(text)))
        return None

    def _allows_exact_file(self, text: str, exact_files: frozenset[str]) -> bool:
        """Verify ``text`` is an exact allowed canonical regular file (or an
        absent sidecar in a real canonical parent), never a symlink, reparse
        point, directory, parent traversal, or case-variant sibling."""
        if not exact_files or self.pathmod is not os.path:
            return False
        if self._has_parent_component(text) or self._has_trailing_sep(text):
            return False
        normalized = os.path.normpath(os.path.abspath(text))
        # Require exact lexical membership and bind to the allowlisted entry before I/O.
        if normalized not in exact_files:
            return False
        trusted = next((entry for entry in exact_files if entry == normalized), None)
        if trusted is None:
            return False

        try:
            info = os.lstat(trusted)
        except FileNotFoundError:
            parent = os.path.dirname(trusted)
            name = os.path.basename(trusted)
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
        return os.path.realpath(trusted) == trusted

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

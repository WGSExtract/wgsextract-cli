"""Cloud-offline stat simulation and read-guard helpers for online-only tests."""

from __future__ import annotations

import builtins
import io
import os
import struct
import sys
import zipfile
import zlib
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from wgsextract_cli.core import paths as core_paths
from wgsextract_cli.core.paths import (
    FILE_ATTRIBUTE_OFFLINE,
    FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
    FILE_ATTRIBUTE_RECALL_ON_OPEN,
)

_OFFLINE_ATTRS = (
    FILE_ATTRIBUTE_OFFLINE,
    FILE_ATTRIBUTE_RECALL_ON_OPEN,
    FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
)
_CLOUD_REPARSE_TAG = 0x9000001A
_SYMLINK_TAG = 0xA000000C
_JUNCTION_TAG = 0xA0000003
_CloudStatKey = tuple[int, int, int, int, int]


def _cloud_stat_key(info: os.stat_result) -> _CloudStatKey:
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size, info.st_ctime_ns


def _fake_stat(base: os.stat_result, *, attrs: int = 0, tag: int = 0) -> Any:
    return SimpleNamespace(
        st_mode=base.st_mode,
        st_ino=base.st_ino,
        st_dev=base.st_dev,
        st_nlink=base.st_nlink,
        st_uid=base.st_uid,
        st_gid=base.st_gid,
        st_size=base.st_size,
        st_atime=base.st_atime,
        st_mtime=base.st_mtime,
        st_ctime=base.st_ctime,
        st_atime_ns=base.st_atime_ns,
        st_mtime_ns=base.st_mtime_ns,
        st_ctime_ns=base.st_ctime_ns,
        st_file_attributes=attrs,
        st_reparse_tag=tag,
    )


def _windows_entry_ids(result: Any) -> Any:
    """A DirEntry.stat(follow_symlinks=False) result as Windows reports it:
    from the directory listing, with st_ino and st_dev 0."""
    fields = {name: getattr(result, name) for name in dir(result) if name[:3] == "st_"}
    return SimpleNamespace(**{**fields, "st_ino": 0, "st_dev": 0})


class _DecoratedEntry:
    """Override stat() and delegate other members to the real entry."""

    def __init__(
        self,
        inner: os.DirEntry[str],
        stat_entry: Callable[[os.DirEntry[str], bool], Any],
    ) -> None:
        self._inner = inner
        self._stat_entry = stat_entry

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def stat(self, *, follow_symlinks: bool = True) -> Any:
        return self._stat_entry(self._inner, follow_symlinks)


class _DecoratedScandir:
    """os.scandir's iterator yielding _DecoratedEntry, usable both as a
    context manager and as an iterator, as os.walk and shutil.rmtree use it."""

    def __init__(
        self, inner: Any, stat_entry: Callable[[os.DirEntry[str], bool], Any]
    ) -> None:
        self._inner = inner
        self._stat_entry = stat_entry

    def __enter__(self) -> _DecoratedScandir:
        self._inner.__enter__()
        return self

    def __exit__(self, *exc_info: Any) -> Any:
        return self._inner.__exit__(*exc_info)

    def __iter__(self) -> _DecoratedScandir:
        return self

    def __next__(self) -> _DecoratedEntry:
        return _DecoratedEntry(next(self._inner), self._stat_entry)

    def close(self) -> None:
        self._inner.close()


def _patch_cloud_stats(
    monkeypatch: pytest.MonkeyPatch,
    offline: dict[_CloudStatKey, tuple[int, int]],
    *,
    windows_entry_ids: bool = False,
) -> None:
    """Simulate cloud attributes for the file generations marked offline.

    ``windows_entry_ids`` also zeroes DirEntry.stat's ids, as Windows does.
    """
    real_os_stat = os.stat
    real_path_stat = Path.stat
    real_path_lstat = Path.lstat
    real_scandir = os.scandir

    def _decorate(result: Any, *, key: _CloudStatKey | None = None) -> Any:
        flags = offline.get(_cloud_stat_key(result) if key is None else key)
        if flags is None:
            return result
        attrs, tag = flags
        return _fake_stat(result, attrs=attrs, tag=tag)

    def stat_entry(entry: os.DirEntry[str], follow_symlinks: bool) -> Any:
        result = entry.stat(follow_symlinks=follow_symlinks)
        info = result
        if sys.platform == "win32" and not result.st_ino:
            # Windows directory enumeration omits the file and volume IDs.
            info = real_os_stat(entry.path, follow_symlinks=follow_symlinks)
        key = _cloud_stat_key(info)
        if windows_entry_ids and not follow_symlinks:
            result = _windows_entry_ids(result)
        return _decorate(result, key=key)

    def fake_os_stat(path: Any, *args: Any, **kwargs: Any) -> Any:
        return _decorate(real_os_stat(path, *args, **kwargs))

    def fake_path_stat(self: Path, *args: Any, **kwargs: Any) -> Any:
        return _decorate(real_path_stat(self, *args, **kwargs))

    def fake_path_lstat(self: Path) -> Any:
        return _decorate(real_path_lstat(self))

    def wrapped_scandir(path: Any = ".") -> _DecoratedScandir:
        return _DecoratedScandir(real_scandir(path), stat_entry)

    monkeypatch.setattr(core_paths, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(os, "stat", fake_os_stat)
    monkeypatch.setattr(Path, "stat", fake_path_stat)
    monkeypatch.setattr(Path, "lstat", fake_path_lstat)
    monkeypatch.setattr(os, "scandir", wrapped_scandir)
    monkeypatch.setattr(os, "supports_fd", os.supports_fd | {wrapped_scandir})


def _forbid_reads(monkeypatch: pytest.MonkeyPatch, forbidden: set[Path]) -> list[str]:
    """Fail immediately if any code opens or reads bytes from ``forbidden``."""
    resolved = {p.resolve() for p in forbidden}
    real_open = builtins.open
    real_os_open = os.open
    real_read_bytes = Path.read_bytes
    real_zip = zipfile.ZipFile
    attempts: list[str] = []

    def _is_forbidden(candidate: Any) -> bool:
        if isinstance(candidate, (str, os.PathLike)):
            try:
                return Path(candidate).resolve() in resolved
            except OSError:
                return False
        return False

    def guarded_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        if _is_forbidden(file):
            attempts.append(f"open:{file}")
            raise AssertionError(f"Unexpected open() on online-only file: {file}")
        return real_open(file, *args, **kwargs)

    def guarded_os_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        dir_fd = kwargs.get("dir_fd")
        if dir_fd is None and _is_forbidden(path):
            attempts.append(f"os.open:{path}")
            raise AssertionError(f"Unexpected os.open() on online-only file: {path}")
        if (
            dir_fd is not None
            and isinstance(path, str)
            and any(item.name == path for item in forbidden)
            and not (flags & getattr(os, "O_DIRECTORY", 0))
        ):
            attempts.append(f"os.open(dir_fd):{path}")
            raise AssertionError(
                f"Unexpected dir_fd os.open() on online-only file: {path}"
            )
        return real_os_open(path, flags, *args, **kwargs)

    def guarded_read_bytes(self: Path) -> bytes:
        if _is_forbidden(self):
            attempts.append(f"read_bytes:{self}")
            raise AssertionError(f"Unexpected read_bytes() on online-only file: {self}")
        return real_read_bytes(self)

    def guarded_zip(file: Any, *args: Any, **kwargs: Any) -> Any:
        if _is_forbidden(file):
            attempts.append(f"ZipFile:{file}")
            raise AssertionError(f"Unexpected ZipFile() on online-only file: {file}")
        return real_zip(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded_open)
    monkeypatch.setattr(io, "open", guarded_open)
    monkeypatch.setattr(os, "open", guarded_os_open)
    monkeypatch.setattr(os, "supports_dir_fd", os.supports_dir_fd | {guarded_os_open})
    monkeypatch.setattr(Path, "read_bytes", guarded_read_bytes)
    monkeypatch.setattr(zipfile, "ZipFile", guarded_zip)
    return attempts


def _write_minimal_bam(path: Path) -> Path:
    header = b"@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:1000\n"
    raw = b"BAM\x01" + struct.pack("<i", len(header)) + header + struct.pack("<i", 1)
    raw += struct.pack("<i", 5) + b"chr1\x00" + struct.pack("<i", 1000)
    compressor = zlib.compressobj(level=6, method=zlib.DEFLATED, wbits=-15)
    cdata = compressor.compress(raw) + compressor.flush()
    bsize = 18 + len(cdata) + 8 - 1
    bgzf_header = (
        b"\x1f\x8b\x08\x04\x00\x00\x00\x00\x00\xff\x06\x00BC\x02\x00"
        + struct.pack("<H", bsize)
    )
    trailer = struct.pack("<II", zlib.crc32(raw) & 0xFFFFFFFF, len(raw) & 0xFFFFFFFF)
    eof = b"\x1f\x8b\x08\x04\x00\x00\x00\x00\x00\xff\x06\x00BC\x02\x00\x1b\x00\x03\x00\x00\x00\x00\x00\x00\x00\x00\x00"
    path.write_bytes(bgzf_header + cdata + trailer + eof)
    return path


def _offline(monkeypatch: pytest.MonkeyPatch, *paths: Path) -> None:
    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(path.stat()): (
                FILE_ATTRIBUTE_OFFLINE | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
                _CLOUD_REPARSE_TAG,
            )
            for path in paths
        },
    )

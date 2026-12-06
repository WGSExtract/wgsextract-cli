"""Atomic, symlink-safe single-file ``genome-config.toml`` writer."""

from __future__ import annotations

import contextlib
import os
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from wgsextract_cli.core.genome_library import (
    GENOME_CONFIG_NAME,
    format_genome_config,
)
from wgsextract_cli.core.mygenomes.catalog import Entry

from .library import _linked, file_stamp
from .library_browse import _directory, _entry_info, canonical_library_scope
from .library_outputs import _locate_dir_in_scope
from .operations import PathGuard, RequestError

_MAX_CONFIG_BYTES = 1 << 20


@dataclass(frozen=True)
class PreparedCatalogSave:
    """Validated in-memory ``genome-config.toml`` update ready for atomic write."""

    mg_entry: Entry
    document: dict[str, Any]
    payload: bytes
    root: Path
    folder_parts: tuple[str, ...]
    allow_missing: bool
    expected_stamp: tuple[int, ...] | None = None
    check_stamp: bool = True


def _verify_writable_config(
    parent: int | Path, *, allow_missing: bool
) -> os.stat_result | None:
    try:
        info = _entry_info(parent, GENOME_CONFIG_NAME)
    except FileNotFoundError:
        if not allow_missing:
            raise RequestError(
                403,
                "path_not_allowed",
                "Refusing to create genome-config.toml outside MyGenomes.",
            ) from None
        return None
    if _linked(info) or not stat.S_ISREG(info.st_mode):
        raise RequestError(
            403,
            "path_not_allowed",
            "Refusing to overwrite a symbolic link or non-regular genome-config.toml.",
        )
    return info


def _check_expected_stamp(
    existing: os.stat_result | None,
    expected_stamp: tuple[int, ...] | None,
) -> None:
    current_stamp = file_stamp(existing) if existing is not None else None
    if current_stamp != expected_stamp:
        raise RequestError(
            409,
            "library_changed",
            f"{GENOME_CONFIG_NAME} changed on disk while saving. Refresh and try again.",
        )


def prepare_catalog_save(
    mg_entry: Entry,
    guard: PathGuard,
    *,
    allow_missing: bool,
    expected_stamp: tuple[int, ...] | None = None,
    check_stamp: bool = True,
) -> PreparedCatalogSave:
    """Validate scope and serialize ``mg_entry`` without touching disk."""
    scope = canonical_library_scope(guard)
    located = _locate_dir_in_scope(mg_entry.folder, scope)
    if located is None:
        raise RequestError(
            403,
            "path_not_allowed",
            "Refusing to write genome-config.toml outside allowed folders.",
        )
    root, folder_parts = located
    document = mg_entry.to_document()
    payload = format_genome_config(document).encode("utf-8")
    return PreparedCatalogSave(
        mg_entry=mg_entry,
        document=document,
        payload=payload,
        root=root,
        folder_parts=folder_parts,
        allow_missing=allow_missing,
        expected_stamp=expected_stamp,
        check_stamp=check_stamp,
    )


def _write_temp_file(
    parent: int | Path, tmp_name: str, payload: bytes, mode: int
) -> None:
    if sys.platform != "win32" and isinstance(parent, int):
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        fd = os.open(tmp_name, flags, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fchmod(stream.fileno(), mode)
                os.fsync(stream.fileno())
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name, dir_fd=parent)
            raise
    else:
        assert isinstance(parent, Path)
        tmp_path = parent / tmp_name
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
        except BaseException:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
            raise


def _replace_into_config(parent: int | Path, tmp_name: str) -> None:
    if sys.platform != "win32" and isinstance(parent, int):
        os.replace(
            tmp_name,
            GENOME_CONFIG_NAME,
            src_dir_fd=parent,
            dst_dir_fd=parent,
        )
    else:
        assert isinstance(parent, Path)
        os.replace(parent / tmp_name, parent / GENOME_CONFIG_NAME)


def _unlink_in_parent(parent: int | Path, name: str) -> None:
    if sys.platform != "win32" and isinstance(parent, int):
        os.unlink(name, dir_fd=parent)
    else:
        assert isinstance(parent, Path)
        (parent / name).unlink()


def save_catalog(prepared: PreparedCatalogSave) -> None:
    """Atomically write ``genome-config.toml`` after checking its load-time stamp."""
    tmp_name = f".{GENOME_CONFIG_NAME}.{uuid4().hex}.tmp"
    with _directory(prepared.root, prepared.folder_parts) as parent:
        try:
            existing = _verify_writable_config(
                parent, allow_missing=prepared.allow_missing
            )
            if prepared.check_stamp:
                _check_expected_stamp(existing, prepared.expected_stamp)
                expected = prepared.expected_stamp
            else:
                expected = file_stamp(existing) if existing is not None else None
            mode = (
                stat.S_IMODE(existing.st_mode) & 0o777
                if existing is not None
                else 0o600
            )
            _write_temp_file(parent, tmp_name, prepared.payload, mode)
            try:
                current = _verify_writable_config(
                    parent, allow_missing=prepared.allow_missing
                )
                _check_expected_stamp(current, expected)
                _replace_into_config(parent, tmp_name)
            except BaseException:
                with contextlib.suppress(OSError):
                    _unlink_in_parent(parent, tmp_name)
                raise
        except OSError as error:
            raise RequestError(
                500,
                "catalog_save_failed",
                f"Could not save {GENOME_CONFIG_NAME}: {error}",
            ) from error
    prepared.mg_entry.raw = prepared.document

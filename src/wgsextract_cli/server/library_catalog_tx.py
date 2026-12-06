"""Transactional, symlink-safe ``genome-config.toml`` staging, commit, and rollback."""

from __future__ import annotations

import contextlib
import logging
import os
import stat
import sys
from collections.abc import Callable, Sequence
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
from .library_browse import (
    _directory,
    _entry_info,
    _open_file,
    canonical_library_scope,
)
from .library_outputs import _locate_dir_in_scope
from .operations import PathGuard, RequestError

_MAX_CONFIG_BYTES = 1 << 20


@dataclass(frozen=True)
class PreparedCatalogSave:
    """Validated in-memory ``genome-config.toml`` update ready for transactional commit."""

    mg_entry: Entry
    document: dict[str, Any]
    payload: bytes
    root: Path
    folder_parts: tuple[str, ...]
    allow_missing: bool


@dataclass(frozen=True)
class _StagedCatalog:
    prepared: PreparedCatalogSave
    tmp_name: str
    backup_name: str | None
    expected_stamp: tuple[int, ...] | None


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


def prepare_catalog_save(
    mg_entry: Entry,
    guard: PathGuard,
    *,
    allow_missing: bool,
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


def _unlink_temp(prepared: PreparedCatalogSave, tmp_name: str) -> None:
    with contextlib.suppress(OSError, RequestError):
        with _directory(prepared.root, prepared.folder_parts) as parent:
            _unlink_in_parent(parent, tmp_name)


def _read_pre_image(
    parent: int | Path,
    prepared: PreparedCatalogSave,
    existing: os.stat_result,
) -> bytes:
    if existing.st_size > _MAX_CONFIG_BYTES:
        raise OSError(f"Existing {GENOME_CONFIG_NAME} exceeds size limit.")
    with _open_file(
        parent,
        prepared.root,
        (*prepared.folder_parts, GENOME_CONFIG_NAME),
        existing,
    ) as stream:
        raw = stream.read(_MAX_CONFIG_BYTES + 1)
    if len(raw) > _MAX_CONFIG_BYTES:
        raise OSError(f"Existing {GENOME_CONFIG_NAME} exceeds size limit.")
    return raw


def _stage_one(prepared: PreparedCatalogSave) -> _StagedCatalog:
    tmp_name = f".{GENOME_CONFIG_NAME}.{uuid4().hex}.tmp"
    backup_name: str | None = None
    with _directory(prepared.root, prepared.folder_parts) as parent:
        try:
            existing = _verify_writable_config(
                parent, allow_missing=prepared.allow_missing
            )
            if existing is not None:
                mode = stat.S_IMODE(existing.st_mode) & 0o777
                expected_stamp: tuple[int, ...] | None = file_stamp(existing)
                original_bytes = _read_pre_image(parent, prepared, existing)
                backup_name = f".{GENOME_CONFIG_NAME}.{uuid4().hex}.bak.tmp"
                _write_temp_file(parent, backup_name, original_bytes, mode)
            else:
                mode = 0o600
                expected_stamp = None
            try:
                _write_temp_file(parent, tmp_name, prepared.payload, mode)
            except BaseException:
                if backup_name is not None:
                    with contextlib.suppress(OSError):
                        _unlink_in_parent(parent, backup_name)
                raise
        except OSError as error:
            raise RequestError(
                500,
                "catalog_save_failed",
                f"Could not save {GENOME_CONFIG_NAME}: {error}",
            ) from error
    return _StagedCatalog(
        prepared=prepared,
        tmp_name=tmp_name,
        backup_name=backup_name,
        expected_stamp=expected_stamp,
    )


def _commit_one(staged: _StagedCatalog) -> None:
    prepared = staged.prepared
    with _directory(prepared.root, prepared.folder_parts) as parent:
        try:
            current = _verify_writable_config(
                parent, allow_missing=prepared.allow_missing
            )
            current_stamp = file_stamp(current) if current is not None else None
            if current_stamp != staged.expected_stamp:
                raise RequestError(
                    409,
                    "library_changed",
                    f"{GENOME_CONFIG_NAME} changed on disk while saving. Refresh and try again.",
                )
            _replace_into_config(parent, staged.tmp_name)
        except OSError as error:
            raise RequestError(
                500,
                "catalog_save_failed",
                f"Could not save {GENOME_CONFIG_NAME}: {error}",
            ) from error


def _rollback_one(staged: _StagedCatalog) -> None:
    prepared = staged.prepared
    with _directory(prepared.root, prepared.folder_parts) as parent:
        if staged.backup_name is not None:
            _verify_writable_config(parent, allow_missing=True)
            _replace_into_config(parent, staged.backup_name)
            return
        existing = _verify_writable_config(parent, allow_missing=True)
        if existing is not None:
            _unlink_in_parent(parent, GENOME_CONFIG_NAME)


def commit_catalog_transaction(
    prepared: Sequence[PreparedCatalogSave],
    on_committed: Callable[[], None] | None = None,
) -> None:
    """Stage all catalog writes, commit them, run ``on_committed``, or roll back all."""
    staged: list[_StagedCatalog] = []
    committed: list[_StagedCatalog] = []
    try:
        for item in prepared:
            staged.append(_stage_one(item))
        while staged:
            current = staged[0]
            _commit_one(current)
            staged.pop(0)
            committed.append(current)
        if on_committed is not None:
            on_committed()
    except BaseException:
        for remaining in staged:
            _unlink_temp(remaining.prepared, remaining.tmp_name)
            if remaining.backup_name is not None:
                _unlink_temp(remaining.prepared, remaining.backup_name)
        for done in reversed(committed):
            try:
                _rollback_one(done)
            except (OSError, RequestError) as rollback_error:
                logging.error(
                    "Could not roll back %s in %s: %s",
                    GENOME_CONFIG_NAME,
                    done.prepared.mg_entry.folder,
                    rollback_error,
                )
        raise
    for done in committed:
        if done.backup_name is not None:
            _unlink_temp(done.prepared, done.backup_name)
        done.prepared.mg_entry.raw = done.prepared.document

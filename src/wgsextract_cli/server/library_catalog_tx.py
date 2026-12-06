"""Transactional, symlink-safe ``genome-config.toml`` staging, commit, and rollback."""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import stat
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from wgsextract_cli.core.atomic_output import atomic_write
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
    payload_sha256: str


@dataclass(frozen=True)
class _CommittedCatalog:
    staged: _StagedCatalog
    committed_stamp: tuple[int, ...] | None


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
        payload_sha256=hashlib.sha256(prepared.payload).hexdigest(),
    )


def _commit_one(staged: _StagedCatalog) -> _CommittedCatalog:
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
        try:
            committed_info = _entry_info(parent, GENOME_CONFIG_NAME)
            committed_stamp: tuple[int, ...] | None = file_stamp(committed_info)
        except OSError:
            committed_stamp = None
    return _CommittedCatalog(staged=staged, committed_stamp=committed_stamp)


def _read_regular_file(
    parent: int | Path,
    root: Path,
    folder_parts: tuple[str, ...],
    name: str,
    info: os.stat_result,
) -> bytes:
    if _linked(info) or not stat.S_ISREG(info.st_mode):
        raise RequestError(
            403,
            "path_not_allowed",
            f"Refusing to read a symbolic link or non-regular {name}.",
        )
    if info.st_size > _MAX_CONFIG_BYTES:
        raise OSError(f"{name} exceeds size limit.")
    with _open_file(parent, root, (*folder_parts, name), info) as stream:
        raw = stream.read(_MAX_CONFIG_BYTES + 1)
    if len(raw) > _MAX_CONFIG_BYTES:
        raise OSError(f"{name} exceeds size limit.")
    return raw


def _rollback_one(done: _CommittedCatalog) -> None:
    staged = done.staged
    prepared = staged.prepared
    with _directory(prepared.root, prepared.folder_parts) as parent:
        existing = _verify_writable_config(parent, allow_missing=True)
        if existing is None:
            if staged.backup_name is None:
                return
            raise RequestError(
                409,
                "catalog_rollback_conflict",
                f"Refusing to roll back {GENOME_CONFIG_NAME} in "
                f"{prepared.mg_entry.folder}: file was removed after commit.",
            )
        if done.committed_stamp is None or file_stamp(existing) != done.committed_stamp:
            raise RequestError(
                409,
                "catalog_rollback_conflict",
                f"Refusing to roll back {GENOME_CONFIG_NAME} in "
                f"{prepared.mg_entry.folder}: a newer edit landed on disk.",
            )
        current_bytes = _read_pre_image(parent, prepared, existing)
        if hashlib.sha256(current_bytes).hexdigest() != staged.payload_sha256:
            raise RequestError(
                409,
                "catalog_rollback_conflict",
                f"Refusing to roll back {GENOME_CONFIG_NAME} in "
                f"{prepared.mg_entry.folder}: a newer edit landed on disk.",
            )
        if staged.backup_name is not None:
            _replace_into_config(parent, staged.backup_name)
            return
        _unlink_in_parent(parent, GENOME_CONFIG_NAME)


def has_pending_catalog_recovery(recovery_path: Path | None) -> bool:
    """Return True if an unfinished catalog transaction requires recovery."""
    return recovery_path is not None and recovery_path.exists()


def _recovery_record(
    tx_id: str,
    status: str,
    staged: Sequence[_StagedCatalog],
    committed: Mapping[str, _CommittedCatalog] | None = None,
    *,
    error: str | None = None,
    rollback_failures: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    for item in staged:
        folder_str = str(item.prepared.mg_entry.folder)
        done = committed.get(folder_str) if committed else None
        entry: dict[str, Any] = {
            "folder": folder_str,
            "tmp_name": item.tmp_name,
            "backup_name": item.backup_name,
            "committed_sha256": item.payload_sha256,
        }
        if done is not None and done.committed_stamp is not None:
            entry["committed_stamp"] = list(done.committed_stamp)
        entries.append(entry)
    record: dict[str, Any] = {
        "version": 1,
        "tx_id": tx_id,
        "status": status,
        "entries": entries,
    }
    if error is not None:
        record["error"] = error
    if rollback_failures:
        record["rollback_failures"] = rollback_failures
    return record


def _write_recovery_record(recovery_path: Path, record: dict[str, Any]) -> None:
    payload = (
        json.dumps(record, sort_keys=True, separators=(",", ":")).encode("utf-8")
        + b"\n"
    )
    atomic_write(recovery_path, payload)


def recover_catalog_transaction(recovery_path: Path, guard: PathGuard) -> bool:
    """Safely roll back an incomplete catalog transaction from its recovery record.

    Preserves conflicting newer edits (raising 409 ``catalog_rollback_conflict``)
    and removes ``recovery_path`` only after every recorded catalog is consistent.
    """
    if not recovery_path.exists():
        return False
    try:
        raw_data = json.loads(recovery_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise RequestError(
            500,
            "catalog_recovery_failed",
            f"Could not read catalog recovery record: {error}",
        ) from error
    entries = raw_data.get("entries") if isinstance(raw_data, dict) else None
    if not isinstance(entries, list):
        raise RequestError(
            500,
            "catalog_recovery_failed",
            "Catalog recovery record is malformed.",
        )
    scope = canonical_library_scope(guard)
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("folder"), str):
            raise RequestError(
                500,
                "catalog_recovery_failed",
                "Catalog recovery record entry is malformed.",
            )
        folder = Path(entry["folder"])
        located = _locate_dir_in_scope(folder, scope)
        if located is None:
            raise RequestError(
                403,
                "path_not_allowed",
                f"Cannot recover {GENOME_CONFIG_NAME} outside allowed folders: {folder}",
            )
        root, folder_parts = located
        tmp_name = entry.get("tmp_name")
        backup_name = entry.get("backup_name")
        committed_sha256 = entry.get("committed_sha256")
        raw_stamp = entry.get("committed_stamp")
        committed_stamp = (
            tuple(int(part) for part in raw_stamp)
            if isinstance(raw_stamp, list)
            else None
        )
        with _directory(root, folder_parts) as parent:
            if isinstance(tmp_name, str) and tmp_name:
                with contextlib.suppress(FileNotFoundError):
                    _unlink_in_parent(parent, tmp_name)
            if isinstance(backup_name, str) and backup_name:
                try:
                    bak_info = _entry_info(parent, backup_name)
                except FileNotFoundError:
                    continue
                backup_bytes = _read_regular_file(
                    parent, root, folder_parts, backup_name, bak_info
                )
                existing = _verify_writable_config(parent, allow_missing=True)
                if existing is None:
                    raise RequestError(
                        409,
                        "catalog_rollback_conflict",
                        f"Cannot recover {GENOME_CONFIG_NAME} in {folder}: "
                        "file was removed after commit.",
                    )
                current_bytes = _read_regular_file(
                    parent, root, folder_parts, GENOME_CONFIG_NAME, existing
                )
                if current_bytes == backup_bytes:
                    _unlink_in_parent(parent, backup_name)
                    continue
                if hashlib.sha256(current_bytes).hexdigest() == committed_sha256 and (
                    committed_stamp is None or file_stamp(existing) == committed_stamp
                ):
                    _replace_into_config(parent, backup_name)
                    continue
                raise RequestError(
                    409,
                    "catalog_rollback_conflict",
                    f"Cannot recover {GENOME_CONFIG_NAME} in {folder}: "
                    "a newer edit landed on disk.",
                )
            existing = _verify_writable_config(parent, allow_missing=True)
            if existing is not None:
                current_bytes = _read_regular_file(
                    parent, root, folder_parts, GENOME_CONFIG_NAME, existing
                )
                if hashlib.sha256(current_bytes).hexdigest() == committed_sha256 and (
                    committed_stamp is None or file_stamp(existing) == committed_stamp
                ):
                    _unlink_in_parent(parent, GENOME_CONFIG_NAME)
                else:
                    raise RequestError(
                        409,
                        "catalog_rollback_conflict",
                        f"Cannot recover {GENOME_CONFIG_NAME} in {folder}: "
                        "a newer edit landed on disk.",
                    )
    recovery_path.unlink(missing_ok=True)
    return True


def commit_catalog_transaction(
    prepared: Sequence[PreparedCatalogSave],
    on_committed: Callable[[], None] | None = None,
    *,
    recovery_path: Path | None = None,
) -> None:
    """Stage all catalog writes, commit them, run ``on_committed``, or roll back all."""
    if prepared and has_pending_catalog_recovery(recovery_path):
        raise RequestError(
            409,
            "catalog_recovery_required",
            "Previous catalog transaction did not finish cleanly; "
            "recover before making further catalog edits.",
        )
    tx_id = uuid4().hex
    staged: list[_StagedCatalog] = []
    all_staged: list[_StagedCatalog] = []
    committed: list[_CommittedCatalog] = []
    journal_written = False
    try:
        for item in prepared:
            staged.append(_stage_one(item))
        all_staged = list(staged)
        if all_staged and recovery_path is not None:
            try:
                _write_recovery_record(
                    recovery_path,
                    _recovery_record(tx_id, "pending", all_staged),
                )
                journal_written = True
            except OSError as error:
                raise RequestError(
                    500,
                    "catalog_save_failed",
                    f"Could not persist catalog transaction journal: {error}",
                ) from error
        while staged:
            current = staged[0]
            done = _commit_one(current)
            staged.pop(0)
            committed.append(done)
        if on_committed is not None:
            on_committed()
    except BaseException as exc:
        for remaining in staged:
            _unlink_temp(remaining.prepared, remaining.tmp_name)
            if remaining.backup_name is not None:
                _unlink_temp(remaining.prepared, remaining.backup_name)
        rollback_failures: list[dict[str, Any]] = []
        has_conflict = False
        has_non_conflict = False
        for done in reversed(committed):
            try:
                _rollback_one(done)
            except (OSError, RequestError) as rollback_error:
                logging.error(
                    "Could not roll back %s in %s: %s",
                    GENOME_CONFIG_NAME,
                    done.staged.prepared.mg_entry.folder,
                    rollback_error,
                )
                code = (
                    rollback_error.code
                    if isinstance(rollback_error, RequestError)
                    else "catalog_rollback_failed"
                )
                if code == "catalog_rollback_conflict":
                    has_conflict = True
                else:
                    has_non_conflict = True
                rollback_failures.append(
                    {
                        "folder": str(done.staged.prepared.mg_entry.folder),
                        "backup_name": done.staged.backup_name,
                        "code": code,
                        "message": str(rollback_error),
                    }
                )
        if rollback_failures:
            if recovery_path is not None:
                status = (
                    "rollback_conflict"
                    if has_conflict and not has_non_conflict
                    else "needs_recovery"
                )
                committed_by_folder = {
                    str(done.staged.prepared.mg_entry.folder): done
                    for done in committed
                }
                with contextlib.suppress(OSError):
                    _write_recovery_record(
                        recovery_path,
                        _recovery_record(
                            tx_id,
                            status,
                            all_staged,
                            committed_by_folder,
                            error=str(exc),
                            rollback_failures=rollback_failures,
                        ),
                    )
            if has_conflict and not has_non_conflict:
                raise RequestError(
                    409,
                    "catalog_rollback_conflict",
                    "Catalog save failed and rollback was skipped to preserve newer "
                    "edits on disk. Resolve the recovery record before deleting files.",
                ) from exc
            raise RequestError(
                500,
                "catalog_rollback_failed",
                "Catalog save failed and rollback could not complete; "
                "a recovery record has been persisted and destructive removals are blocked.",
            ) from exc
        if journal_written and recovery_path is not None:
            with contextlib.suppress(OSError):
                recovery_path.unlink(missing_ok=True)
        raise
    for done in committed:
        if done.staged.backup_name is not None:
            _unlink_temp(done.staged.prepared, done.staged.backup_name)
        done.staged.prepared.mg_entry.raw = done.staged.prepared.document
    if journal_written and recovery_path is not None:
        with contextlib.suppress(OSError):
            recovery_path.unlink(missing_ok=True)

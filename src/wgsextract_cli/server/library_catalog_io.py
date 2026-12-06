"""Atomic, symlink-safe single-file ``genome-config.toml`` reader and writer."""

from __future__ import annotations

import contextlib
import os
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from wgsextract_cli.core.config import mygenomes_library
from wgsextract_cli.core.genome_library import (
    GENOME_CONFIG_NAME,
    format_genome_config,
)
from wgsextract_cli.core.mygenomes.catalog import Entry, entry_from_raw, path_key
from wgsextract_cli.core.paths import is_cloud_offline
from wgsextract_cli.core.sample_workspace import WORKSPACE_FILE

from .library import _linked, file_stamp
from .library_browse import (
    _directory,
    _entry_info,
    _open_file,
    canonical_library_scope,
)
from .library_outputs import (
    _dir_inside_scope,
    _find_dir_parts_in_scope,
    _locate_dir_in_scope,
)
from .operations import PathGuard, RequestError

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

_MAX_CONFIG_BYTES = 1 << 20


@dataclass(frozen=True)
class LoadedCatalog:
    """Result of reading ``genome-config.toml`` from a folder."""

    entry: Entry | None = None
    stamp: tuple[int, ...] | None = None
    unreadable: bool = False
    online_only: bool = False


def _mygenomes_root(scope: PathGuard) -> Path | None:
    try:
        raw = mygenomes_library()
    except (OSError, ValueError):
        return None
    if not raw:
        return None
    try:
        candidate = Path(raw).expanduser().absolute()
    except (OSError, RuntimeError, ValueError):
        return None
    if not candidate.is_dir() or not _dir_inside_scope(candidate, scope):
        return None
    return candidate


def _has_marked_mygenomes_ancestor(
    folder: Path, mg_root: Path, scope: PathGuard
) -> bool:
    rel_parts = folder.relative_to(mg_root).parts
    for depth in range(1, len(rel_parts)):
        ancestor = mg_root.joinpath(*rel_parts[:depth])
        located = _locate_dir_in_scope(ancestor, scope)
        if located is None:
            return True
        anc_root, anc_parts = located
        try:
            with _directory(anc_root, anc_parts) as parent:
                for marker in (GENOME_CONFIG_NAME, WORKSPACE_FILE):
                    try:
                        _entry_info(parent, marker)
                        return True
                    except FileNotFoundError:
                        continue
        except (OSError, RequestError):
            return True
    return False


def _can_create_mygenomes_config(
    folder: Path, mg_root: Path | None, scope: PathGuard
) -> bool:
    if mg_root is None or folder == mg_root or not folder.is_relative_to(mg_root):
        return False
    return not _has_marked_mygenomes_ancestor(folder, mg_root, scope)


def _load_catalog(
    folder: Path | None, guard: PathGuard, *, allow_create: bool = True
) -> LoadedCatalog:
    """Load an existing MyGenomes entry via a pinned no-follow handle, tracking load stamp and errors."""
    if folder is None:
        return LoadedCatalog()
    scope = canonical_library_scope(guard)
    located = _find_dir_parts_in_scope(folder, scope)
    if located is None:
        return LoadedCatalog()
    root, folder_parts = located
    mg_root = _mygenomes_root(scope)
    in_mg_library = (
        mg_root is not None and folder != mg_root and folder.is_relative_to(mg_root)
    )
    entry_id = (
        folder.relative_to(mg_root).as_posix()
        if in_mg_library and mg_root is not None
        else folder.name
    )
    try:
        with _directory(root, folder_parts) as parent:
            try:
                info = _entry_info(parent, GENOME_CONFIG_NAME)
            except FileNotFoundError:
                if not allow_create or not _can_create_mygenomes_config(
                    folder, mg_root, scope
                ):
                    return LoadedCatalog()
                return LoadedCatalog(entry=entry_from_raw(folder, entry_id, {}))
            except OSError:
                return LoadedCatalog(unreadable=True)
            if _linked(info) or not stat.S_ISREG(info.st_mode):
                return LoadedCatalog(unreadable=True)
            if is_cloud_offline(info):
                return LoadedCatalog(unreadable=True, online_only=True)
            if info.st_size > _MAX_CONFIG_BYTES:
                return LoadedCatalog(unreadable=True)
            stamp = file_stamp(info)
            with _open_file(
                parent, root, (*folder_parts, GENOME_CONFIG_NAME), info
            ) as stream:
                raw_bytes = stream.read(_MAX_CONFIG_BYTES + 1)
            if len(raw_bytes) > _MAX_CONFIG_BYTES:
                return LoadedCatalog(unreadable=True)
    except RequestError as error:
        if error.code == "not_found":
            return LoadedCatalog()
        return LoadedCatalog(unreadable=True)
    except OSError:
        return LoadedCatalog(unreadable=True)
    try:
        parsed = tomllib.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return LoadedCatalog(unreadable=True)
    if not isinstance(parsed, dict):
        return LoadedCatalog(unreadable=True)
    raw_entry = parsed.get("entry")
    if raw_entry is not None and not isinstance(raw_entry, dict):
        return LoadedCatalog(unreadable=True)
    raw_files = parsed.get("files")
    if raw_files is not None and (
        not isinstance(raw_files, list)
        or any(not isinstance(item, dict) for item in raw_files)
    ):
        return LoadedCatalog(unreadable=True)
    if isinstance(raw_entry, dict):
        raw_excluded = raw_entry.get("excluded")
        if raw_excluded is not None and not isinstance(raw_excluded, list):
            return LoadedCatalog(unreadable=True)
    try:
        mg_entry = entry_from_raw(folder, entry_id, parsed)
        _ = [path_key(path) for path in mg_entry.primary.values()]
        _ = [path_key(item.path) for item in mg_entry.files]
        _ = [path_key(folder / rel) for rel in mg_entry.excluded]
    except (RuntimeError, ValueError):
        return LoadedCatalog(unreadable=True)
    return LoadedCatalog(entry=mg_entry, stamp=stamp)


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
    if is_cloud_offline(info):
        raise RequestError(
            409,
            "online_only",
            f"{GENOME_CONFIG_NAME} is online-only; make it available offline before updating it.",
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

"""Atomic, symlink-safe single-file ``genome-config.toml`` reader and writer."""

from __future__ import annotations

import contextlib
import logging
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
    genome_config_lock,
)
from wgsextract_cli.core.mygenomes.catalog import (
    Entry,
    entry_from_raw,
    is_malformed_catalog,
    path_key,
)
from wgsextract_cli.core.paths import is_cloud_offline, retry_windows_file_in_use
from wgsextract_cli.core.sample_workspace import WORKSPACE_FILE
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.policy import load_default_policy

from .library import _linked, file_stamp
from .library_browse import (
    _directory,
    _entry_info,
    _open_file,
    canonical_library_scope,
)
from .library_outputs import (
    _find_dir_parts_in_scope,
    _locate_dir_in_scope,
)
from .operations import PathGuard, RequestError

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

_MAX_CONFIG_BYTES = load_default_policy().limits.library.max_catalog_bytes


@dataclass(frozen=True)
class LoadedCatalog:
    """Result of reading ``genome-config.toml`` from a folder."""

    entry: Entry | None = None
    stamp: tuple[int, ...] | None = None
    unreadable: bool = False
    online_only: bool = False


@dataclass(frozen=True)
class MyGenomesRootStatus:
    """The configured My Genomes root as seen through ``scope``: ``root`` when
    it can be opened, else ``inaccessible`` when it is in scope and exists (or
    can't be told apart from existing) but can't be opened. An unset, absent
    or out-of-scope root is neither."""

    root: Path | None = None
    inaccessible: bool = False


def mygenomes_root_status(scope: PathGuard) -> MyGenomesRootStatus:
    try:
        raw = mygenomes_library()
    except (OSError, ValueError):
        return MyGenomesRootStatus()
    if not raw:
        return MyGenomesRootStatus()
    try:
        candidate = Path(raw).expanduser().absolute()
    except (OSError, RuntimeError, ValueError):
        return MyGenomesRootStatus()
    located = _find_dir_parts_in_scope(candidate, scope)
    if located is None:
        return MyGenomesRootStatus()
    root, parts = located
    try:
        with _directory(root, parts):
            pass
    except RequestError as error:
        # Only a root that isn't there holds no catalogs; one that can't be
        # opened may hide them.
        return MyGenomesRootStatus(inaccessible=error.code != "not_found")
    return MyGenomesRootStatus(root=candidate)


def _mygenomes_root(scope: PathGuard) -> Path | None:
    return mygenomes_root_status(scope).root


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
    if not isinstance(parsed, dict) or is_malformed_catalog(parsed, folder):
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
        # O_BINARY keeps Windows from writing the LF line endings as CRLF.
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        fd = os.open(tmp_path, flags, 0o600)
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
    # Unpinned: Windows refuses to rename into a folder held without write sharing.
    with _directory(prepared.root, prepared.folder_parts, pin=False) as parent:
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

            config_path = prepared.root.joinpath(
                *prepared.folder_parts, GENOME_CONFIG_NAME
            )
            committed = False

            def publish() -> None:
                nonlocal committed
                if committed:
                    return
                # The lock the CLI takes too: no other save of this catalog
                # can pass its stamp check before this one replaces it. It is
                # made in the folder opened above, never at a path that may
                # since lead elsewhere.
                with genome_config_lock(
                    config_path, verified_parent=parent
                ) as confirm_held:
                    current = _verify_writable_config(
                        parent, allow_missing=prepared.allow_missing
                    )
                    _check_expected_stamp(current, expected)
                    confirm_held()
                    _replace_into_config(parent, tmp_name)
                    committed = True

            try:
                retry_windows_file_in_use(publish)
            except BaseException as error:
                if not committed:
                    with contextlib.suppress(OSError):
                        _unlink_in_parent(parent, tmp_name)
                    raise
                if not isinstance(error, Exception):
                    raise
                # Saved: only removing the lock failed, which the next save
                # reclaims. Reporting a failure would undo what depends on it.
                logging.warning(
                    f"Saved {config_path}, but couldn't remove its lock: {error}"
                )
        except OSError as error:
            raise RequestError(
                500,
                "catalog_save_failed",
                f"Could not save {GENOME_CONFIG_NAME}: {error}",
            ) from error
        except WGSExtractError as error:
            raise RequestError(409, "conflict", str(error)) from error
    prepared.mg_entry.raw = prepared.document

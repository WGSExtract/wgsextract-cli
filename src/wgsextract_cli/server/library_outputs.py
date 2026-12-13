"""Symlink-safe file verification and confirmed deletion of generated outputs."""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import logging
import os
import stat
import sys
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli.core.file_lock import try_local_lock
from wgsextract_cli.core.folder_scope import is_network_path
from wgsextract_cli.core.mygenomes.catalog import path_key
from wgsextract_cli.core.paths import retry_windows_file_in_use
from wgsextract_cli.policy import (
    destructive_disabled_code,
    is_deletable_origin,
    lab_file_protected_code,
    lab_file_protected_text,
)

from .library import _linked, file_stamp
from .library_browse import _directory, _entry_info, canonical_library_scope
from .operations import PathGuard, RequestError
from .transport import LibraryFile, LibraryRemovableFile

_FORMAT_INDEX_SUFFIXES: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    ((".bam",), (".bai", ".csi")),
    ((".cram",), (".crai",)),
    (
        (".vcf", ".vcf.gz", ".vcf.bgz", ".gvcf", ".gvcf.gz", ".gvcf.bgz", ".bcf"),
        (".tbi", ".csi"),
    ),
)

SidecarStamp = tuple[str, tuple[int, ...]]
_DirOwnerKey = tuple[Path, tuple[str, ...]]
_DirOwnerCache = dict[_DirOwnerKey, dict[str, set[str]] | None]
_UNREADABLE_OWNER = ""
_LEGACY_QUARANTINE_DIR = ".wgse-delete-quarantine"
_LEGACY_SLOT_LOCK_SUFFIX = ".lock"
_LOGGER = logging.getLogger(__name__)


def destructive_removal_blocker(
    *,
    truncated: bool,
    provenance_incomplete: bool,
    provenance_online_only: bool = False,
) -> RequestError | None:
    """Return a fail-closed error when destructive removal is unsafe."""
    if truncated:
        return RequestError(
            409,
            "library_truncated",
            "Cannot delete generated outputs while the library scan is truncated.",
        )
    if provenance_online_only:
        return RequestError(
            409,
            "provenance_incomplete",
            "Cannot delete generated outputs while a MyGenomes genome-config.toml is online-only; make it available offline first.",
        )
    if provenance_incomplete:
        return RequestError(
            409,
            "provenance_incomplete",
            "Cannot delete generated outputs while MyGenomes catalog discovery is incomplete.",
        )
    return None


@dataclass(frozen=True)
class VerifiedFile:
    """A regular, non-symlink file verified under an allowed root."""

    root: Path
    parts: tuple[str, ...]
    path: Path
    info: os.stat_result


def _find_allowed_root(
    path: Path, scope: PathGuard
) -> tuple[Path, tuple[str, ...]] | None:
    if not path.is_absolute():
        return None
    for root in sorted(scope.roots, key=lambda item: len(item.parts), reverse=True):
        if is_network_path(str(root)):
            continue
        if path.parts[: len(root.parts)] != root.parts or path == root:
            continue
        parts = path.parts[len(root.parts) :]
        if any(
            not part
            or part in {".", ".."}
            or "\0" in part
            or "/" in part
            or "\\" in part
            for part in parts
        ):
            return None
        return root, parts
    return None


def _find_dir_parts_in_scope(
    folder: Path, scope: PathGuard
) -> tuple[Path, tuple[str, ...]] | None:
    if not folder.is_absolute() or not scope.allows(folder):
        return None
    for root in sorted(scope.roots, key=lambda item: len(item.parts), reverse=True):
        if is_network_path(str(root)):
            continue
        if folder.parts[: len(root.parts)] != root.parts:
            continue
        parts = folder.parts[len(root.parts) :]
        if any(
            not part
            or part in {".", ".."}
            or "\0" in part
            or "/" in part
            or "\\" in part
            for part in parts
        ):
            return None
        return root, parts
    return None


def _locate_dir_in_scope(
    folder: Path, scope: PathGuard
) -> tuple[Path, tuple[str, ...]] | None:
    found = _find_dir_parts_in_scope(folder, scope)
    if found is None:
        return None
    root, parts = found
    try:
        with _directory(root, parts):
            return root, parts
    except RequestError:
        return None


def _dir_inside_scope(folder: Path, scope: PathGuard) -> bool:
    return _locate_dir_in_scope(folder, scope) is not None


def verify_regular_file_in_root(path: Path, guard: PathGuard) -> VerifiedFile:
    """Verify ``path`` is a regular file inside ``guard`` with no symlinks along the path."""
    scope = canonical_library_scope(guard)
    located = _find_allowed_root(path, scope)
    if located is None or not scope.allows(path):
        raise RequestError(
            403,
            "path_not_allowed",
            "Refusing to access a file outside allowed folders or through a symbolic link.",
        )
    root, parts = located
    try:
        with _directory(root, parts[:-1]) as parent:
            info = _entry_info(parent, parts[-1])
    except (OSError, RequestError):
        raise RequestError(
            403,
            "path_not_allowed",
            "Refusing to access a file outside allowed folders or through a symbolic link.",
        ) from None
    if _linked(info) or not stat.S_ISREG(info.st_mode):
        raise RequestError(
            403,
            "path_not_allowed",
            "Refusing to access a symbolic link or non-regular file.",
        )
    return VerifiedFile(root=root, parts=parts, path=path, info=info)


def _deletion_error(error: OSError, name: str) -> RequestError:
    """Map an OSError from unlinking ``name`` to its request error."""
    if isinstance(error, FileNotFoundError):
        return RequestError(
            409,
            "library_changed",
            "The file changed before deletion. Refresh and review it again.",
        )
    return RequestError(500, "delete_failed", f"Could not delete {name}: {error}")


def _restore_legacy_file(slot: int | Path, parent: int | Path, name: str) -> None:
    """Move ``name`` from a legacy quarantine slot back to ``parent`` without overwriting."""
    if sys.platform == "win32":
        assert isinstance(slot, Path) and isinstance(parent, Path)
        # Windows os.rename refuses to replace an existing destination.
        retry_windows_file_in_use(lambda: os.rename(slot / name, parent / name))
        return
    assert isinstance(slot, int) and isinstance(parent, int)
    # Hard links never replace an existing target. If hard links are unsupported
    # or refused (for example on exFAT/FAT32/SMB), let the error propagate so
    # recovery leaves the stranded file in place rather than risking clobbering
    # a newer file via replace().
    try:
        os.link(name, name, src_dir_fd=slot, dst_dir_fd=parent, follow_symlinks=False)
    except FileExistsError:
        if not os.path.samestat(_entry_info(slot, name), _entry_info(parent, name)):
            raise
    os.unlink(name, dir_fd=slot)


def _restore_legacy_slot_entries(
    slot: int | Path,
    parent: int | Path,
    folder_path: Path,
    slot_path: Path,
) -> None:
    """Restore regular non-symlink files from an opened legacy quarantine slot."""
    with os.scandir(slot) as files:
        file_names = [item.name for item in files]
    for file_name in file_names:
        try:
            info = _entry_info(slot, file_name)
            if _linked(info) or not stat.S_ISREG(info.st_mode):
                continue
            _restore_legacy_file(slot, parent, file_name)
            _LOGGER.warning(
                "Restored %s from legacy quarantine.",
                folder_path / file_name,
            )
        except (OSError, NotImplementedError) as error:
            _LOGGER.warning(
                "Could not restore legacy quarantined file %s: %s",
                slot_path / file_name,
                error,
            )


def _remove_empty_legacy_slot(quarantine: int | Path, slot_name: str) -> bool:
    """Remove an empty legacy slot; return True if gone, False if entries remain."""
    try:
        if sys.platform != "win32":
            assert isinstance(quarantine, int)
            os.rmdir(slot_name, dir_fd=quarantine)
        else:
            assert isinstance(quarantine, Path)
            (quarantine / slot_name).rmdir()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


def _recover_legacy_slot(
    quarantine: int | Path,
    parent: int | Path,
    root: Path,
    folder: tuple[str, ...],
    slot_name: str,
    euid: int | None,
) -> None:
    """Acquire ``<slot>.lock``, validate and restore ``slot_name``, and clean up if empty."""
    folder_path = root.joinpath(*folder)
    quarantine_path = folder_path / _LEGACY_QUARANTINE_DIR
    slot_path = quarantine_path / slot_name
    lock_name = f"{slot_name}{_LEGACY_SLOT_LOCK_SUFFIX}"

    try:
        lock_info = _entry_info(quarantine, lock_name)
    except FileNotFoundError:
        try:
            slot_info = _entry_info(quarantine, slot_name)
        except OSError:
            return
        if not _linked(slot_info) and stat.S_ISDIR(slot_info.st_mode):
            _LOGGER.warning(
                "Skipping legacy quarantine slot %s: lock %s is missing.",
                slot_path,
                lock_name,
            )
        return
    except OSError as error:
        _LOGGER.warning(
            "Skipping legacy quarantine slot %s: lock %s cannot be checked: %s",
            slot_path,
            lock_name,
            error,
        )
        return

    if (
        _linked(lock_info)
        or not stat.S_ISREG(lock_info.st_mode)
        or (euid is not None and lock_info.st_uid != euid)
    ):
        _LOGGER.warning(
            "Skipping legacy quarantine slot %s: lock %s is unverifiable.",
            slot_path,
            lock_name,
        )
        return

    removed = False
    with contextlib.ExitStack() as locked:
        try:
            if sys.platform != "win32":
                assert isinstance(quarantine, int)
                held = locked.enter_context(
                    try_local_lock(lock_name, dir_fd=quarantine)
                )
            else:
                assert isinstance(quarantine, Path)
                held = locked.enter_context(try_local_lock(quarantine / lock_name))
        except OSError as error:
            _LOGGER.warning(
                "Skipping legacy quarantine slot %s: lock %s cannot be acquired: %s",
                slot_path,
                lock_name,
                error,
            )
            return
        if not held:
            _LOGGER.warning(
                "Skipping busy legacy quarantine slot %s: lock %s is held.",
                slot_path,
                lock_name,
            )
            return

        if sys.platform != "win32":
            assert isinstance(quarantine, int) and isinstance(parent, int)
            dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            try:
                slot_fd = os.open(slot_name, dir_flags, dir_fd=quarantine)
            except FileNotFoundError:
                removed = True
            except OSError as error:
                _LOGGER.warning(
                    "Skipping legacy quarantine slot %s: %s",
                    slot_path,
                    error,
                )
                return
            else:
                try:
                    opened_info = os.fstat(slot_fd)
                    if not stat.S_ISDIR(opened_info.st_mode) or (
                        euid is not None and opened_info.st_uid != euid
                    ):
                        return
                    _restore_legacy_slot_entries(
                        slot_fd, parent, folder_path, slot_path
                    )
                finally:
                    os.close(slot_fd)
                removed = _remove_empty_legacy_slot(quarantine, slot_name)
            if removed:
                with contextlib.suppress(OSError):
                    os.unlink(lock_name, dir_fd=quarantine)
            return

        assert isinstance(quarantine, Path) and isinstance(parent, Path)
        try:
            slot_info = _entry_info(quarantine, slot_name)
        except FileNotFoundError:
            removed = True
        except OSError as error:
            _LOGGER.warning(
                "Skipping legacy quarantine slot %s: %s",
                slot_path,
                error,
            )
            return
        else:
            if _linked(slot_info) or not stat.S_ISDIR(slot_info.st_mode):
                _LOGGER.warning(
                    "Skipping legacy quarantine slot %s: not a regular directory.",
                    slot_path,
                )
                return
            try:
                with _directory(
                    root, (*folder, _LEGACY_QUARANTINE_DIR, slot_name), pin=False
                ) as slot_handle:
                    assert isinstance(slot_handle, Path)
                    _restore_legacy_slot_entries(
                        slot_handle, parent, folder_path, slot_path
                    )
            except RequestError as error:
                if error.status == 404:
                    removed = True
                else:
                    _LOGGER.warning(
                        "Skipping legacy quarantine slot %s: %s",
                        slot_path,
                        error,
                    )
                    return
            else:
                removed = _remove_empty_legacy_slot(quarantine, slot_name)

    if removed and sys.platform == "win32":
        assert isinstance(quarantine, Path)
        with contextlib.suppress(OSError):
            retry_windows_file_in_use((quarantine / lock_name).unlink)


def _recover_legacy_quarantine(root: Path, folder: tuple[str, ...]) -> None:
    """Restore files stranded in a legacy v0.15.0 ``.wgse-delete-quarantine`` slot."""
    folder_path = root.joinpath(*folder)
    quarantine_path = folder_path / _LEGACY_QUARANTINE_DIR
    try:
        if sys.platform != "win32":
            euid = os.geteuid()
            with _directory(root, folder, pin=False) as parent:
                assert isinstance(parent, int)
                dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                try:
                    quarantine_fd = os.open(
                        _LEGACY_QUARANTINE_DIR, dir_flags, dir_fd=parent
                    )
                except FileNotFoundError:
                    return
                except OSError as error:
                    if error.errno in {errno.ELOOP, errno.ENOTDIR}:
                        return
                    raise
                try:
                    q_info = os.fstat(quarantine_fd)
                    if not stat.S_ISDIR(q_info.st_mode) or q_info.st_uid != euid:
                        return
                    with os.scandir(quarantine_fd) as slots:
                        slot_names = [
                            entry.name
                            for entry in slots
                            if not entry.name.endswith(_LEGACY_SLOT_LOCK_SUFFIX)
                        ]
                    for slot_name in slot_names:
                        _recover_legacy_slot(
                            quarantine_fd, parent, root, folder, slot_name, euid
                        )
                finally:
                    os.close(quarantine_fd)
                with contextlib.suppress(OSError):
                    os.rmdir(_LEGACY_QUARANTINE_DIR, dir_fd=parent)
            return

        try:
            q_info = quarantine_path.lstat()
        except OSError:
            return
        if _linked(q_info) or not stat.S_ISDIR(q_info.st_mode):
            return
        # Unpinned: Windows refuses renames into a folder held without write sharing.
        with _directory(root, (*folder, _LEGACY_QUARANTINE_DIR), pin=False) as q_handle:
            assert isinstance(q_handle, Path)
            with os.scandir(q_handle) as slots:
                slot_names = [
                    entry.name
                    for entry in slots
                    if not entry.name.endswith(_LEGACY_SLOT_LOCK_SUFFIX)
                ]
            for slot_name in slot_names:
                _recover_legacy_slot(
                    q_handle, folder_path, root, folder, slot_name, None
                )
        with contextlib.suppress(OSError):
            quarantine_path.rmdir()
    except (OSError, RequestError) as error:
        _LOGGER.warning(
            "Could not recover legacy quarantine %s: %s", quarantine_path, error
        )


def unlink_verified_file(
    target: VerifiedFile,
    guard: PathGuard,
    *,
    expected_stamp: tuple[int, ...] | None = None,
) -> None:
    """Delete ``target`` inside its verified parent folder, never following symlinks."""
    scope = canonical_library_scope(guard)
    if not scope.allows(target.path):
        raise RequestError(
            403,
            "path_not_allowed",
            "Refusing to delete a file outside allowed folders.",
        )
    folder, name = target.parts[:-1], target.parts[-1]
    _recover_legacy_quarantine(target.root, folder)
    with _directory(target.root, folder, pin=True) as parent:
        # Mapped here: _directory reports any OSError left to it as a denial.
        def _check_and_unlink() -> None:
            info = _entry_info(parent, name)
            if _linked(info) or not stat.S_ISREG(info.st_mode):
                raise RequestError(
                    403,
                    "path_not_allowed",
                    "Refusing to delete a symbolic link or non-regular file.",
                )
            if expected_stamp is not None and file_stamp(info) != expected_stamp:
                raise RequestError(
                    409,
                    "library_changed",
                    "The file changed before deletion. Refresh and review it again.",
                )
            if sys.platform != "win32":
                assert isinstance(parent, int)
                os.unlink(name, dir_fd=parent)
            else:
                assert isinstance(parent, Path)
                (parent / name).unlink()

        try:
            if sys.platform != "win32":
                _check_and_unlink()
            else:
                retry_windows_file_in_use(_check_and_unlink)
        except OSError as error:
            raise _deletion_error(error, name) from None


def _format_index_candidates(path: Path) -> list[Path]:
    """Return format-valid index sidecar candidate paths beside ``path``."""
    lower = path.name.lower()
    suffixes: tuple[str, ...] = ()
    for data_suffixes, idx_suffixes in _FORMAT_INDEX_SUFFIXES:
        if lower.endswith(data_suffixes):
            suffixes = idx_suffixes
            break
    candidates: list[Path] = []
    for suffix in suffixes:
        for candidate in (Path(f"{path}{suffix}"), path.with_suffix(suffix)):
            if candidate != path and candidate not in candidates:
                candidates.append(candidate)
    return candidates


def _protected_index_keys(retained_paths: Iterable[Path]) -> set[str]:
    """Normalized keys for retained files and any format-valid sidecars they own."""
    protected: set[str] = set()
    for retained in retained_paths:
        protected.add(path_key(retained))
        for candidate in _format_index_candidates(retained):
            protected.add(path_key(candidate))
    return protected


def _dir_sidecar_owners(
    root: Path,
    dir_parts: tuple[str, ...],
    dir_path: Path,
    cache: _DirOwnerCache,
) -> dict[str, set[str]] | None:
    """Build or reuse a per-directory map of sidecar ``path_key`` -> owner keys.

    Returns ``None`` if the directory cannot be inspected (fail closed).
    """
    cache_key: _DirOwnerKey = (root, dir_parts)
    if cache_key in cache:
        return cache[cache_key]
    owners_by_sidecar: dict[str, set[str]] = {}
    try:
        with _directory(root, dir_parts) as parent:
            if sys.platform != "win32" and isinstance(parent, int):
                names = os.listdir(parent)
            else:
                assert isinstance(parent, Path)
                names = os.listdir(parent)
            for name in names:
                sibling = dir_path / name
                candidates = _format_index_candidates(sibling)
                if not candidates:
                    continue
                try:
                    info = _entry_info(parent, name)
                except FileNotFoundError:
                    continue
                except OSError:
                    owner_key = _UNREADABLE_OWNER
                else:
                    if stat.S_ISDIR(info.st_mode):
                        continue
                    owner_key = path_key(sibling)
                for candidate in candidates:
                    owners_by_sidecar.setdefault(path_key(candidate), set()).add(
                        owner_key
                    )
    except (OSError, RequestError):
        cache[cache_key] = None
        return None
    cache[cache_key] = owners_by_sidecar
    return owners_by_sidecar


def _has_other_disk_owner(
    candidate: VerifiedFile,
    deleting_keys: Collection[str],
    owner_cache: _DirOwnerCache,
) -> bool:
    """Return True if a retained sibling on disk could validly own ``candidate``.

    Fails closed (returns True) if the parent directory cannot be inspected so a
    lab file omitted by a truncated scan can never lose its index sidecar.
    """
    owners_by_sidecar = _dir_sidecar_owners(
        candidate.root, candidate.parts[:-1], candidate.path.parent, owner_cache
    )
    if owners_by_sidecar is None:
        return True
    candidate_key = path_key(candidate.path)
    owners = owners_by_sidecar.get(candidate_key)
    if not owners:
        return False
    return any(
        owner_key != candidate_key and owner_key not in deleting_keys
        for owner_key in owners
    )


def verified_indexes(
    path: Path,
    guard: PathGuard,
    *,
    protected_keys: Collection[str] = (),
    deleting_keys: Collection[str] | None = None,
    owner_cache: _DirOwnerCache | None = None,
) -> list[VerifiedFile]:
    """Return format-valid index sidecars beside ``path`` verified in-root and non-symlink."""
    effective_deleting = (
        {path_key(path)} if deleting_keys is None else set(deleting_keys)
    )
    cache: _DirOwnerCache = {} if owner_cache is None else owner_cache
    verified: list[VerifiedFile] = []
    for candidate in _format_index_candidates(path):
        if path_key(candidate) in protected_keys:
            continue
        try:
            checked = verify_regular_file_in_root(candidate, guard)
        except RequestError:
            continue
        if _has_other_disk_owner(checked, effective_deleting, cache):
            continue
        verified.append(checked)
    verified.sort(key=lambda item: str(item.path))
    return verified


def removable_outputs_plan(
    files: list[LibraryFile],
    locations: Mapping[str, Path],
    guard: PathGuard,
    *,
    retained_paths: Iterable[Path] = (),
) -> tuple[list[LibraryRemovableFile], dict[str, list[SidecarStamp]]]:
    """List verified generated outputs and exact sidecar stamps for preview/validation."""
    gen_ids = {file["id"] for file in files if is_deletable_origin(file.get("origin"))}
    all_retained = list(retained_paths) + [
        path for fid, path in locations.items() if fid not in gen_ids
    ]
    protected = _protected_index_keys(all_retained)
    deleting_keys = {path_key(locations[fid]) for fid in gen_ids if fid in locations}
    owner_cache: _DirOwnerCache = {}
    items: list[LibraryRemovableFile] = []
    sidecar_stamps: dict[str, list[SidecarStamp]] = {}
    for file in files:
        if not is_deletable_origin(file.get("origin")):
            continue
        path = locations.get(file["id"])
        if path is None:
            continue
        try:
            verified = verify_regular_file_in_root(path, guard)
        except RequestError:
            continue
        sidecars = verified_indexes(
            path,
            guard,
            protected_keys=protected,
            deleting_keys=deleting_keys,
            owner_cache=owner_cache,
        )
        sidecar_stamps[file["id"]] = [
            (str(item.path), file_stamp(item.info)) for item in sidecars
        ]
        items.append(
            LibraryRemovableFile(
                id=file["id"],
                name=file["name"],
                path=str(path),
                size_bytes=verified.info.st_size,
                indexes=[str(item.path) for item in sidecars],
            )
        )
    return items, sidecar_stamps


def removable_outputs_version(
    library_version: str,
    person_id: str,
    sidecar_stamps: Mapping[str, list[SidecarStamp]],
) -> str:
    """Bind the library version and exact previewed sidecar paths/stamps into a token."""
    payload = json.dumps(
        ["removable-outputs", library_version, person_id, sidecar_stamps],
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(payload).hexdigest()


def removable_outputs_list(
    files: list[LibraryFile],
    locations: Mapping[str, Path],
    guard: PathGuard,
    *,
    retained_paths: Iterable[Path] = (),
) -> list[LibraryRemovableFile]:
    """List verified generated output files (and verified index sidecars) for preview."""
    items, _ = removable_outputs_plan(
        files, locations, guard, retained_paths=retained_paths
    )
    return items


def delete_verified_outputs(
    file_ids: list[str],
    person_files: Mapping[str, LibraryFile],
    locations: Mapping[str, Path],
    stamps: Mapping[str, tuple[int, ...]],
    guard: PathGuard,
    *,
    expected_sidecars: Mapping[str, list[SidecarStamp]] | None = None,
    retained_paths: Iterable[Path] = (),
) -> list[str]:
    """Validate every requested generated output before deleting any file on disk.

    Never deletes lab files, never follows symlinks, and never deletes outside
    allowed roots. Deduplicates shared sidecar targets while preserving every
    per-target identity check.
    """
    if not guard.allow_destructive:
        raise RequestError(
            403,
            destructive_disabled_code(),
            "Deleting generated outputs requires enabling confirmed removals "
            "(serve --allow-destructive).",
        )
    delete_id_set = set(file_ids)
    all_retained = list(retained_paths) + [
        path for fid, path in locations.items() if fid not in delete_id_set
    ]
    protected = _protected_index_keys(all_retained)
    deleting_keys = {
        path_key(locations[fid]) for fid in delete_id_set if fid in locations
    }
    owner_cache: _DirOwnerCache = {}
    plan: dict[str, tuple[VerifiedFile, tuple[int, ...]]] = {}
    for file_id in file_ids:
        file = person_files.get(file_id)
        if file is None:
            raise RequestError(
                404, "not_found", "This generated output is no longer available."
            )
        if not is_deletable_origin(file.get("origin")):
            protected_notice = lab_file_protected_text()
            lower_notice = (
                protected_notice[0].lower() + protected_notice[1:]
                if protected_notice
                else "lab and original files are never deleted."
            )
            raise RequestError(
                403,
                lab_file_protected_code(),
                f"Cannot delete {file['name']}: {lower_notice}",
            )
        path = locations.get(file_id)
        if path is None:
            raise RequestError(
                404, "not_found", "This generated output is no longer available."
            )
        verified = verify_regular_file_in_root(path, guard)
        expected = stamps.get(file_id)
        if expected is None or file_stamp(verified.info) != expected:
            raise RequestError(
                409,
                "library_changed",
                "The file changed before deletion. Refresh and review it again.",
            )
        main_key = path_key(verified.path)
        if main_key in plan:
            if plan[main_key][1] != expected:
                raise RequestError(
                    409,
                    "library_changed",
                    "The file changed before deletion. Refresh and review it again.",
                )
        else:
            plan[main_key] = (verified, expected)
        sidecars = verified_indexes(
            path,
            guard,
            protected_keys=protected,
            deleting_keys=deleting_keys,
            owner_cache=owner_cache,
        )
        if expected_sidecars is not None:
            actual_stamps = [
                (str(item.path), file_stamp(item.info)) for item in sidecars
            ]
            expected_list = sorted(
                (
                    (spath, sstamp)
                    for spath, sstamp in expected_sidecars.get(file_id, [])
                    if path_key(Path(spath)) not in protected
                ),
                key=lambda item: item[0],
            )
            if actual_stamps != expected_list:
                raise RequestError(
                    409,
                    "library_changed",
                    "The file changed before deletion. Refresh and review it again.",
                )
        for sidecar in sidecars:
            sidecar_key = path_key(sidecar.path)
            sidecar_stamp = file_stamp(sidecar.info)
            if sidecar_key in plan:
                if plan[sidecar_key][1] != sidecar_stamp:
                    raise RequestError(
                        409,
                        "library_changed",
                        "The file changed before deletion. Refresh and review it again.",
                    )
            else:
                plan[sidecar_key] = (sidecar, sidecar_stamp)

    deleted: list[str] = []
    for target, expected_stamp in plan.values():
        unlink_verified_file(target, guard, expected_stamp=expected_stamp)
        deleted.append(str(target.path))
    return deleted

"""Shared My Genomes catalog reads for the local HTTP server library.

Classic My Genomes (`wgsextract library`) and New UI Library (`/v1/library`)
share `<mygenomes_library>/<Entry>/genome-config.toml` as their single source
of truth so entries, renames, file assignments, removals, and visibility edits
carry over immediately when switching between views. Writes to those
catalogs live in ``library_mygenomes_writes``.
"""

from __future__ import annotations

import os
import stat
import sys
import threading
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from wgsextract_cli.core.dataless_io import (
    OnlineOnlyError,
    without_dataless_materialization,
)
from wgsextract_cli.core.folder_scope import (
    is_disallowed_root_path,
    is_network_path,
    is_unc_share_path,
    open_anchored_root_fd,
    supports_safe_dir_fd_links,
)
from wgsextract_cli.core.mygenomes.catalog import (
    CatalogFile,
    Entry,
)
from wgsextract_cli.core.mygenomes.files import microarray_vendor
from wgsextract_cli.core.mygenomes.library import entries as mygenomes_entries
from wgsextract_cli.core.paths import dataless_read_refused, is_cloud_offline
from wgsextract_cli.core.sample_state import WorkspaceState
from wgsextract_cli.core.sample_workspace import SampleWorkspace
from wgsextract_cli.core.sample_workspace_format import WORKSPACE_FILE

from .library import (
    _add_facts,
    _header_only,
    _id,
    _kind,
    _linked,
    _workspace,
    file_stamp,
)
from .library_browse import _apple_path, canonical_library_scope
from .path_guard import PathGuard, RequestError
from .transport import LibraryFile

if sys.platform == "win32":
    from wgsextract_cli.core.windows_no_reparse import verify_windows_anchored_dir

if TYPE_CHECKING:
    from .library import FileKind, LibraryScan


def canonical_dir(path: Path) -> Path:
    """Canonical on-disk directory path matching ``canonical_library_scope``."""
    return canonical_library_scope(PathGuard([path])).roots[0]


def anchored_mygenomes_dir(
    approved_root: Path,
    *,
    allow_missing: bool = False,
    for_write: bool = False,
) -> Path:
    """Verify ``approved_root`` is reachable without following any link.

    Never re-resolves ``approved_root`` into a new authorization boundary.
    Fails closed with 403 ``path_not_allowed`` if ``approved_root`` or any
    existing ancestor has been replaced by a symbolic link or junction, or if
    a write targets a network or device path.
    """
    raw = os.fspath(approved_root)
    if (
        "\0" in raw
        or not approved_root.is_absolute()
        or is_disallowed_root_path(raw)
        or (for_write and is_network_path(raw))
    ):
        raise RequestError(
            403,
            "path_not_allowed",
            "My Genomes catalog operations require an approved local folder.",
        )
    if supports_safe_dir_fd_links():
        try:
            fd = open_anchored_root_fd(approved_root, allow_missing=allow_missing)
        except FileNotFoundError:
            raise
        except OSError:
            raise RequestError(
                403,
                "path_not_allowed",
                "Refusing to access My Genomes through a symbolic link or replaced root.",
            ) from None
        if fd is not None:
            try:
                if sys.platform == "darwin":
                    actual = _apple_path(fd)
                    if os.path.samestat(os.fstat(fd), actual.stat()):
                        return actual
            except OSError:
                pass
            finally:
                os.close(fd)
        return approved_root
    if sys.platform == "win32":
        if is_unc_share_path(raw):
            drive, tail = os.path.splitdrive(raw)
            current = Path(drive + os.path.sep)
            for part in (p for p in tail.split(os.path.sep) if p and p != "."):
                current = current / part
                try:
                    info = current.lstat()
                except FileNotFoundError:
                    if allow_missing:
                        return approved_root
                    raise
                except OSError:
                    raise RequestError(
                        403,
                        "path_not_allowed",
                        "Refusing to access My Genomes through a replaced root.",
                    ) from None
                if _linked(info) or not stat.S_ISDIR(info.st_mode):
                    raise RequestError(
                        403,
                        "path_not_allowed",
                        "Refusing to access My Genomes through a symbolic link or replaced root.",
                    )
            return approved_root
        try:
            verify_windows_anchored_dir(approved_root, allow_missing=allow_missing)
        except FileNotFoundError:
            raise
        except (OSError, ValueError):
            raise RequestError(
                403,
                "path_not_allowed",
                "Refusing to access My Genomes through a symbolic link or replaced root.",
            ) from None
        return approved_root
    raise RequestError(
        403,
        "path_not_allowed",
        "Safe My Genomes root verification is unavailable on this platform.",
    )


def ensure_anchored_mygenomes_dir(approved_root: Path) -> Path:
    """Verify ``approved_root`` is anchored for writes, creating missing tail folders safely."""
    canon_root = anchored_mygenomes_dir(
        approved_root, allow_missing=True, for_write=True
    )
    if sys.platform != "win32" and supports_safe_dir_fd_links():
        flags = os.O_DIRECTORY | os.O_NOFOLLOW
        search = getattr(os, "O_SEARCH", getattr(os, "O_PATH", os.O_RDONLY))
        names = canon_root.parts[1:]
        try:
            descriptor = os.open(
                canon_root.anchor, flags | (search if names else os.O_RDONLY)
            )
        except OSError:
            raise RequestError(
                403,
                "path_not_allowed",
                "Refusing to write My Genomes through a replaced root.",
            ) from None
        try:
            for index, name in enumerate(names, start=1):
                access = os.O_RDONLY if index == len(names) else search
                try:
                    child = os.open(name, flags | access, dir_fd=descriptor)
                except FileNotFoundError:
                    try:
                        os.mkdir(name, dir_fd=descriptor)
                    except FileExistsError:
                        pass
                    child = os.open(name, flags | access, dir_fd=descriptor)
                os.close(descriptor)
                descriptor = child
        except OSError:
            raise RequestError(
                403,
                "path_not_allowed",
                "Refusing to write My Genomes through a symbolic link or replaced root.",
            ) from None
        finally:
            os.close(descriptor)
        return anchored_mygenomes_dir(canon_root, allow_missing=False, for_write=True)
    try:
        canon_root.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise RequestError(
            403,
            "path_not_allowed",
            "Refusing to write My Genomes through a replaced root.",
        ) from None
    return anchored_mygenomes_dir(canon_root, allow_missing=False, for_write=True)


def _dataless_basename(parent: Path, name: str, info: os.stat_result) -> str | None:
    """Recover the on-disk spelling without opening the file or picking another hard link."""
    folded = unicodedata.normalize("NFC", name).casefold()
    matching_name = None
    with os.scandir(parent) as listing:
        for entry in listing:
            if entry.name == name:
                return name
            entry_folded = unicodedata.normalize("NFC", entry.name).casefold()
            if entry_folded == folded and os.path.samestat(
                info, entry.stat(follow_symlinks=False)
            ):
                matching_name = entry.name
    return matching_name


def canonical_file(
    path: Path, *, refuse_dataless: bool = False
) -> tuple[Path, os.stat_result] | None:
    """Canonical non-symlink local regular file path and stat, or None."""
    raw = os.fspath(path)
    if "\0" in raw or is_network_path(raw) or not path.is_absolute():
        return None
    try:
        info = path.lstat()
    except OSError:
        return None
    if _linked(info) or not stat.S_ISREG(info.st_mode):
        return None
    # F_GETPATH needs an open descriptor; use only directory and stat
    # metadata for a placeholder so inventory and origin lookup don't hydrate it.
    if sys.platform == "darwin" and not is_cloud_offline(info):
        try:
            fd = os.open(raw, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                finfo = os.fstat(fd)
                if not stat.S_ISREG(finfo.st_mode) or not os.path.samestat(info, finfo):
                    return None
                actual = _apple_path(fd)
                return actual, finfo
            finally:
                os.close(fd)
        except OSError as error:
            if not dataless_read_refused(error):
                return None
            if refuse_dataless:
                raise OnlineOnlyError(path) from error
            # Eviction raced the lstat; fall back to directory metadata.
    parent = canonical_dir(path.parent)
    try:
        name = (
            _dataless_basename(parent, path.name, info)
            if sys.platform == "darwin"
            else path.name
        )
        if name is None:
            return None
        resolved = parent / name
        check = resolved.lstat()
    except OSError:
        return None
    if (
        _linked(check)
        or not stat.S_ISREG(check.st_mode)
        or not os.path.samestat(info, check)
    ):
        return None
    return resolved, check


_GENOME_ROLES = frozenset({"fastq", "alignment", "vcf", "microarray", "fasta"})
_ALLOWED_CACHE_LOCK = threading.Lock()


_ALLOWED_CACHE: dict[
    Path,
    tuple[tuple[tuple[str, int, int], ...], frozenset[str], frozenset[str]],
] = {}


def clear_allowed_cache() -> None:
    """Clear the process-global catalog allowlist cache between served requests."""
    with _ALLOWED_CACHE_LOCK:
        _ALLOWED_CACHE.clear()


def _catalog_stamp(canon_root: Path) -> tuple[tuple[str, int, int], ...]:
    """Cheap mtime/size fingerprint of ``canon_root`` and its entry configs."""
    items: list[tuple[str, int, int]] = []
    try:
        root_stat = canon_root.stat()
    except OSError:
        return ()
    items.append(("", root_stat.st_mtime_ns, root_stat.st_size))
    pending: list[tuple[Path, int]] = [(canon_root, 1)]
    while pending:
        folder, depth = pending.pop()
        try:
            with os.scandir(folder) as listing:
                children = sorted(
                    (entry for entry in listing if entry.is_dir(follow_symlinks=False)),
                    key=lambda e: e.name,
                )
        except OSError:
            continue
        for child in children:
            if child.name.startswith("."):
                continue
            child_path = Path(child.path)
            config = child_path / "genome-config.toml"
            try:
                cfg_stat = config.stat()
                items.append(
                    (
                        child_path.relative_to(canon_root).as_posix(),
                        cfg_stat.st_mtime_ns,
                        cfg_stat.st_size,
                    )
                )
            except OSError:
                if depth < 3:
                    pending.append((child_path, depth + 1))
    return tuple(items)


@dataclass
class CatalogSnapshot:
    root: Path
    entries_by_person: dict[str, Entry] = field(default_factory=dict)
    person_folders: dict[str, tuple[Path, Path]] = field(default_factory=dict)
    names: dict[str, str] = field(default_factory=dict)
    notes: dict[str, str] = field(default_factory=dict)
    relationships: dict[str, str] = field(default_factory=dict)
    removed: set[str] = field(default_factory=set)
    active_people: set[str] = field(default_factory=set)
    files: dict[str, tuple[LibraryFile, str]] = field(default_factory=dict)
    stamps: dict[str, tuple[int, ...]] = field(default_factory=dict)
    locations: dict[str, Path] = field(default_factory=dict)
    workspaces: dict[str, tuple[SampleWorkspace, WorkspaceState]] = field(
        default_factory=dict
    )
    hidden: set[str] = field(default_factory=set)
    # People whose genome-config.toml can't be read; listed from their folder,
    # with destructive removal blocked until the catalog is fixed.
    unreadable: set[str] = field(default_factory=set)
    folder_entries: list[
        tuple[Path, str, Entry, tuple[SampleWorkspace, WorkspaceState] | None]
    ] = field(default_factory=list)
    checked_files: set[Path] = field(default_factory=set)
    dynamic_online_only: bool = False


@without_dataless_materialization()
def load_mygenomes_catalog(mygenomes_root: Path, guard: PathGuard) -> CatalogSnapshot:
    """Read My Genomes entries without mutating disk."""
    canon_root = anchored_mygenomes_dir(mygenomes_root, allow_missing=True)
    snapshot = CatalogSnapshot(root=canon_root)
    if not canon_root.is_dir():
        return snapshot
    unreadable: list[Path] = []
    found = mygenomes_entries(canon_root, include_removed=True, unreadable=unreadable)
    snapshot.unreadable = {_id(canonical_dir(folder)) for folder in unreadable}
    for entry in found:
        folder = canonical_dir(entry.folder)
        person_id = _id(folder)
        snapshot.entries_by_person[person_id] = entry
        snapshot.person_folders[person_id] = (folder, canon_root)
        snapshot.names[person_id] = entry.name
        if entry.note:
            snapshot.notes[person_id] = entry.note
        if entry.relationship:
            snapshot.relationships[person_id] = entry.relationship
        if entry.removed:
            snapshot.removed.add(person_id)
            continue
        snapshot.active_people.add(person_id)
        snapshot.checked_files.add(folder / "genome-config.toml")
        ws_path = folder / WORKSPACE_FILE
        if guard.allows(ws_path):
            snapshot.checked_files.add(ws_path)
        workspace = _workspace(folder, guard, read_facts=True)
        snapshot.folder_entries.append((folder, person_id, entry, workspace))
        resolved_files: list[
            tuple[CatalogFile, Path, os.stat_result, FileKind, bool]
        ] = []
        for catalog_entry in entry.files:
            if catalog_entry.role not in _GENOME_ROLES:
                continue
            snapshot.checked_files.add(catalog_entry.path)
            resolved = canonical_file(catalog_entry.path)
            if resolved is None:
                continue
            canon_path, info = resolved
            snapshot.checked_files.add(canon_path)
            online_only = is_cloud_offline(info)
            try:
                kind = _kind(canon_path, allow_read=not online_only)
                if (
                    kind is None
                    and not online_only
                    and catalog_entry.role == "microarray"
                    and microarray_vendor(canon_path) is not None
                ):
                    kind = "RAW"
                if (
                    not online_only
                    and kind == "RAW"
                    and _header_only(canon_path, info.st_size)
                ):
                    continue
            except OSError as error:
                if not dataless_read_refused(error):
                    continue
                online_only = True
                snapshot.dynamic_online_only = True
                kind = _kind(canon_path, allow_read=False)
            if kind is not None:
                resolved_files.append(
                    (catalog_entry, canon_path, info, kind, online_only)
                )
        external_parents = {
            canon_path.parent
            for _, canon_path, _, _, _ in resolved_files
            if not canon_path.is_relative_to(folder)
        }
        for catalog_entry, canon_path, info, kind, online_only in resolved_files:
            file_id = _id(canon_path)
            file = LibraryFile(
                id=file_id,
                name=canon_path.name,
                kind=kind,
                size_bytes=info.st_size,
                status="online_only" if online_only else "ready",
                origin=catalog_entry.origin,
            )
            if canon_path.is_relative_to(folder):
                if canon_path.parent != folder:
                    file["folder"] = canon_path.parent.relative_to(folder).as_posix()
            else:
                ancestors = [
                    parent
                    for parent in external_parents
                    if parent != canon_path.parent
                    and canon_path.parent.is_relative_to(parent)
                ]
                if ancestors:
                    top_dir = min(ancestors, key=lambda p: len(p.parts))
                    file["folder"] = canon_path.parent.relative_to(top_dir).as_posix()
                elif catalog_entry.origin == "generated":
                    file["folder"] = canon_path.parent.name
            if workspace is not None and file["status"] != "online_only":
                _add_facts(file, canon_path, *workspace)
                snapshot.workspaces[file_id] = workspace
            snapshot.files[file_id] = (file, person_id)
            snapshot.stamps[file_id] = file_stamp(info)
            snapshot.locations[file_id] = canon_path
            if catalog_entry.hidden:
                snapshot.hidden.add(file_id)
    return snapshot


_INDEX_SUFFIXES: dict[str, tuple[str, ...]] = {
    "BAM": (".bai", ".csi"),
    "CRAM": (".crai", ".csi"),
    "VCF": (".tbi", ".csi", ".idx"),
    "gVCF": (".tbi", ".csi", ".idx"),
    "dFASTA": (".fai", ".gzi"),
    "hFASTA": (".fai", ".gzi"),
}


@without_dataless_materialization()
def _catalogued_path_sets(
    mygenomes_root: Path,
) -> tuple[frozenset[str], frozenset[str]]:
    """Return ``(read_allowed_paths, indexable_primary_paths)`` for ``mygenomes_root``."""
    try:
        canon_root = anchored_mygenomes_dir(mygenomes_root, allow_missing=True)
    except RequestError:
        return frozenset(), frozenset()
    if not canon_root.is_dir():
        return frozenset(), frozenset()
    stamp = _catalog_stamp(canon_root)
    with _ALLOWED_CACHE_LOCK:
        cached = _ALLOWED_CACHE.get(canon_root)
        if cached is not None and cached[0] == stamp:
            return cached[1], cached[2]
    allowed: set[str] = set()
    indexable: set[str] = set()
    # An unreadable catalog allows none of its files.
    for entry in mygenomes_entries(canon_root, include_removed=False, unreadable=[]):
        for catalog_entry in entry.files:
            if catalog_entry.hidden or catalog_entry.role not in _GENOME_ROLES:
                continue
            resolved = canonical_file(catalog_entry.path)
            if resolved is None:
                continue
            canon_path, info = resolved
            online_only = is_cloud_offline(info)
            try:
                kind = _kind(canon_path, allow_read=not online_only)
                if (
                    kind is None
                    and not online_only
                    and catalog_entry.role == "microarray"
                    and microarray_vendor(canon_path) is not None
                ):
                    kind = "RAW"
            except OSError as error:
                if not dataless_read_refused(error):
                    continue
                kind = _kind(canon_path, allow_read=False)
            if kind is None:
                continue
            allowed.add(str(canon_path))
            if kind in _INDEX_SUFFIXES:
                indexable.add(str(canon_path))
            if kind in ("dFASTA", "hFASTA"):
                dfasta_sidecars: list[Path] = [Path(f"{canon_path}.fai")]
                if canon_path.name.lower().endswith((".gz", ".bgz")):
                    dfasta_sidecars.append(Path(f"{canon_path}.gzi"))
                sidecar_candidates = tuple(dfasta_sidecars)
            else:
                sidecar_candidates = tuple(
                    candidate
                    for suffix in _INDEX_SUFFIXES.get(kind, ())
                    for candidate in (
                        Path(f"{canon_path}{suffix}"),
                        canon_path.with_suffix(suffix),
                    )
                )
            for candidate in sidecar_candidates:
                if candidate == canon_path:
                    continue
                try:
                    cinfo = candidate.lstat()
                except FileNotFoundError:
                    allowed.add(str(candidate))
                    continue
                except OSError:
                    continue
                if not _linked(cinfo) and stat.S_ISREG(cinfo.st_mode):
                    allowed.add(str(candidate))
    frozen_allowed = frozenset(allowed)
    frozen_indexable = frozenset(indexable)
    with _ALLOWED_CACHE_LOCK:
        _ALLOWED_CACHE[canon_root] = (stamp, frozen_allowed, frozen_indexable)
    return frozen_allowed, frozen_indexable


def catalogued_allowed_paths(mygenomes_root: Path) -> frozenset[str]:
    """Exact local file paths (and adjacent index paths) catalogued in ``mygenomes_root``."""
    return _catalogued_path_sets(mygenomes_root)[0]


def catalogued_indexable_paths(mygenomes_root: Path) -> frozenset[str]:
    """Exact canonical primary genome files eligible for adjacent index repair."""
    return _catalogued_path_sets(mygenomes_root)[1]


def add_catalog_person_folders(
    mygenomes_root: Path, scanned: LibraryScan, guard: PathGuard
) -> None:
    """Add active My Genomes entry folders to a scan's person folders."""
    catalog = load_mygenomes_catalog(mygenomes_root, guard)
    for person_id in catalog.active_people:
        scanned.person_folders.setdefault(person_id, catalog.person_folders[person_id])


def overlay_mygenomes(
    mygenomes_root: Path,
    scanned: LibraryScan,
    registry: Any,
    guard: PathGuard,
    names: dict[str, str],
    files: dict[str, tuple[LibraryFile, str | None]],
    stamps: dict[str, tuple[int, ...]],
    locations: dict[str, Path],
) -> CatalogSnapshot:
    """Layer My Genomes entries and catalogued files onto a filesystem scan."""
    catalog = load_mygenomes_catalog(mygenomes_root, guard)
    for folder, person_id, entry, workspace in catalog.folder_entries:
        for file_id in list(files):
            path = locations[file_id]
            if not path.is_relative_to(folder):
                continue
            if entry.is_excluded(path):
                if file_id not in catalog.files:
                    catalog.hidden.add(file_id)
                continue
            file_item, _ = files[file_id]
            files[file_id] = (file_item, person_id)
            if workspace is not None and file_id not in scanned.workspaces:
                scanned.workspaces[file_id] = workspace
    for person_id, name in catalog.names.items():
        names[person_id] = name
        scanned.person_folders[person_id] = catalog.person_folders[person_id]
    for file_id, (file_item, person_id) in catalog.files.items():
        files[file_id] = (file_item, person_id)
        stamps[file_id] = catalog.stamps[file_id]
        locations[file_id] = catalog.locations[file_id]
        if file_id in catalog.workspaces:
            scanned.workspaces[file_id] = catalog.workspaces[file_id]
    return catalog

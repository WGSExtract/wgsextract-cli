"""Server-local assignments and display preferences; source folders stay untouched."""

import hashlib
import json
import os
import re
import threading
import time
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, TypedDict, cast
from uuid import uuid4

from wgsextract_cli.core import dataless_io
from wgsextract_cli.core.atomic_output import atomic_write
from wgsextract_cli.core.dataless_io import without_dataless_materialization
from wgsextract_cli.core.folder_scope import is_disallowed_root_path, is_network_path
from wgsextract_cli.core.mygenomes.files import Origin
from wgsextract_cli.core.mygenomes.not_genomes import reference_roots
from wgsextract_cli.core.paths import (
    dataless_read_refused,
    is_cloud_offline,
    is_darwin_platform,
)
from wgsextract_cli.core.ref_library.assets import reference_genomes_dir
from wgsextract_cli.core.ref_library.resolver import library_roots
from wgsextract_cli.core.utils import WGSExtractError

from .conversion_jobs import library_provenance_lock
from .library import (
    _RACY_MTIME_NS,
    LibraryScan,
    WatchedFiles,
    _id,
    dir_cache_stamp,
    file_cache_stamp,
    file_stamp,
    lstat_file_stamp,
    scan_library,
    stat_ctime_reliable,
)
from .library_active import SourceStamp
from .library_browse import canonical_library_scope, genome_selection
from .library_folder_index import PersonFolderIndex
from .library_lineage import LibraryIdentity, LibraryResult
from .library_metadata import (
    MyGenomesOverlay,
    RemovedCatalogRecord,
    RemovedPrimaryRecord,
    apply_job_origins,
    apply_visibility_batch,
    commit_person_edit,
    commit_primary_update,
    delete_verified_outputs,
    destructive_removal_blocker,
    discover_source_overlays,
    mutate_primary,
    refresh_mygenomes_overlays,
    removable_outputs_plan,
    removable_outputs_version,
    sync_deleted_output_catalogs,
)
from .library_mygenomes import (
    _catalog_stamp,
    add_catalog_person_folders,
    canonical_dir,
)
from .library_mygenomes_writes import (
    apply_mygenomes_edit,
    apply_mygenomes_registration,
    catalog_error,
    create_person_in_mygenomes,
    migrate_registry_to_mygenomes,
)
from .library_origin_edits import apply_origin_batch
from .library_sex import LibrarySexScreen, SexCacheKey
from .library_snapshot import (
    Location as Location,
)
from .library_snapshot import (
    ResolvedScan as ResolvedScan,
)
from .library_snapshot import (
    apply_job_enrichment,
    combine_library,
    encoded_json,
    enrich_static_snapshot,
    resolve_scan,
    selection_file,
)
from .library_variant_facts import VariantVerdicts
from .operations import PathGuard, RequestError
from .transport import (
    LIBRARY_VERSION_PATTERN,
    CoverageSummary,
    Library,
    LibraryFile,
    LibraryPerson,
    LibraryPersonCreated,
    LibraryPersonRemoved,
    LibraryRegistration,
    LibraryRemovableOutputs,
    LibraryRevision,
)

MAX_RECORDS = 2_000
_PREVIEW_REGISTRY_LIMIT = 4 << 20
_MAX_RACY_DIR_NAMES = 2_048


def _darwin_availability_required() -> bool:
    return dataless_io.IS_DARWIN or is_darwin_platform()


def _has_pending_sex(library: Library) -> bool:
    return any(
        file.get("sex_pending") or file.get("sex_refreshing")
        for file in (
            *library["unlisted"],
            *library["unassigned"],
            *(item for person in library["people"] for item in person["files"]),
        )
    )


@dataclass(frozen=True)
class _ScanCacheEntry:
    roots: tuple[Path, ...]
    references: tuple[Path, ...]
    scan: LibraryScan
    watched_dirs: dict[Path, tuple[int, ...] | None]
    watched_files: dict[Path, tuple[int, ...]]
    racy_dir_names: dict[Path, frozenset[str]]
    racy_content_files: frozenset[Path]


def _clone_file(file: LibraryFile) -> LibraryFile:
    cloned = cast("LibraryFile", dict(file))
    if "sex_evidence" in file:
        cloned["sex_evidence"] = cast("dict[str, object]", dict(file["sex_evidence"]))  # type: ignore[typeddict-item]
    if "observed_sex" in file:
        cloned["observed_sex"] = cast("dict[str, object]", dict(file["observed_sex"]))  # type: ignore[typeddict-item]
    return cloned


def _clone_scan(scanned: LibraryScan) -> LibraryScan:
    people: list[LibraryPerson] = []
    for person in scanned.people:
        cloned_person = cast("LibraryPerson", dict(person))
        cloned_person["files"] = [_clone_file(file) for file in person["files"]]
        people.append(cloned_person)
    return LibraryScan(
        people=people,
        unassigned=[_clone_file(file) for file in scanned.unassigned],
        stamps=scanned.stamps.copy(),
        locations=scanned.locations.copy(),
        truncated=scanned.truncated,
        person_folders=scanned.person_folders.copy(),
        workspaces=scanned.workspaces.copy(),
    )


def _clone_json(value: object) -> object:
    if isinstance(value, dict):
        return {k: _clone_json(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clone_json(item) for item in value]
    return value


def _lstat_dir_optional(path: Path) -> tuple[int, ...] | None:
    try:
        return dir_cache_stamp(path.lstat())
    except OSError:
        return None


def _lstat_file_optional(path: Path) -> tuple[int, ...] | None:
    return lstat_file_stamp(path)


def _guard_cache_key(
    guard: PathGuard,
) -> tuple[tuple[Path, ...], bool, bool, Path | None]:
    return (
        guard.roots,
        guard.allow_destructive,
        guard.allow_reference_removal,
        guard.catalog_root,
    )


@dataclass(frozen=True)
class _SnapshotCacheEntry:
    guard_key: tuple[tuple[Path, ...], bool, bool, Path | None]
    browse_key: tuple[tuple[Path, ...], bool, bool, Path | None]
    include_unlisted: bool
    ref_roots: tuple[str | None, str | None]
    sex_revision: int
    sex_keys: frozenset[SexCacheKey]
    scan_entry: _ScanCacheEntry
    root_ancestors: dict[Path, tuple[int, ...] | None]
    extra_dirs: dict[Path, tuple[int, ...] | None]
    extra_racy_dir_names: dict[Path, frozenset[str]]
    extra_files: dict[Path, tuple[int, ...] | None]
    library: Library
    identity_ids: dict[LibraryIdentity, str]
    locations: dict[str, Path]
    stamps: dict[str, tuple[int, ...]]
    registry_origins: dict[str, Origin]
    all_overlays: tuple[MyGenomesOverlay, ...]


def _watch_extra_dir(
    path: Path,
    now_ns: int,
    watched_dirs: Mapping[Path, tuple[int, ...] | None],
    extra_dirs: dict[Path, tuple[int, ...] | None],
    extra_racy_dir_names: dict[Path, frozenset[str]],
) -> bool:
    """Watch an authorized directory; return False if a bounded watch cannot be established."""
    if path in watched_dirs or path in extra_dirs:
        return True
    try:
        info = path.lstat()
    except OSError:
        extra_dirs[path] = None
        return True
    extra_dirs[path] = dir_cache_stamp(info)
    if now_ns - info.st_mtime_ns < _RACY_MTIME_NS:
        names: list[str] = []
        try:
            with os.scandir(path) as listing:
                for item in listing:
                    if len(names) >= _MAX_RACY_DIR_NAMES:
                        return False
                    names.append(item.name)
        except OSError:
            return False
        extra_racy_dir_names[path] = frozenset(names)
    return True


def _watch_root_ancestors(
    guard: PathGuard, browse_guard: PathGuard
) -> dict[Path, tuple[int, ...] | None]:
    ancestors: dict[Path, tuple[int, ...] | None] = {}
    for root in (*guard.roots, *browse_guard.roots):
        current = root
        while True:
            if current not in ancestors:
                ancestors[current] = _lstat_dir_optional(current)
            if current == current.parent:
                break
            current = current.parent
    return ancestors


def _collect_snapshot_watches(
    registry_path: Path,
    registry_stamp: tuple[int, ...] | None,
    verdicts_path: Path,
    verdicts_stamp: tuple[int, ...] | None,
    mygenomes_root: Path | None,
    guard: PathGuard,
    browse_guard: PathGuard,
    scan_entry: _ScanCacheEntry,
    resolved: ResolvedScan,
    enrichment_watched_files: Mapping[Path, tuple[int, ...] | None],
) -> tuple[
    dict[Path, tuple[int, ...] | None],
    dict[Path, tuple[int, ...] | None],
    dict[Path, frozenset[str]],
    dict[Path, tuple[int, ...] | None],
    bool,
]:
    now_ns = time.time_ns()
    cacheable = True
    root_ancestors = _watch_root_ancestors(guard, browse_guard)
    extra_dirs: dict[Path, tuple[int, ...] | None] = {}
    extra_racy_dir_names: dict[Path, frozenset[str]] = {}
    extra_files: dict[Path, tuple[int, ...] | None] = {
        registry_path: registry_stamp,
        verdicts_path: verdicts_stamp,
    }
    if mygenomes_root is not None:
        if not _watch_extra_dir(
            mygenomes_root,
            now_ns,
            scan_entry.watched_dirs,
            extra_dirs,
            extra_racy_dir_names,
        ):
            cacheable = False
        pending_mg: list[tuple[Path, int]] = [(mygenomes_root, 1)]
        seen_mg = 0
        while pending_mg and cacheable:
            mg_dir, depth = pending_mg.pop()
            try:
                with os.scandir(mg_dir) as listing:
                    for item in listing:
                        seen_mg += 1
                        if seen_mg > _MAX_RACY_DIR_NAMES:
                            cacheable = False
                            break
                        if item.name.startswith(".") or not item.is_dir(
                            follow_symlinks=False
                        ):
                            continue
                        sub = Path(item.path)
                        if not _watch_extra_dir(
                            sub,
                            now_ns,
                            scan_entry.watched_dirs,
                            extra_dirs,
                            extra_racy_dir_names,
                        ):
                            cacheable = False
                            break
                        cfg = sub / "genome-config.toml"
                        if cfg not in scan_entry.watched_files:
                            extra_files[cfg] = _lstat_file_optional(cfg)
                        if extra_files.get(cfg) is None and depth < 3:
                            pending_mg.append((sub, depth + 1))
            except OSError:
                cacheable = False
    for watched_dir in resolved.watched_dirs:
        if not _watch_extra_dir(
            watched_dir,
            now_ns,
            scan_entry.watched_dirs,
            extra_dirs,
            extra_racy_dir_names,
        ):
            cacheable = False
    for folder in resolved.person_folders.values():
        cfg = folder / "genome-config.toml"
        if cfg not in scan_entry.watched_files:
            extra_files[cfg] = _lstat_file_optional(cfg)
    for overlay in resolved.all_overlays():
        cfg = overlay.folder / "genome-config.toml"
        if cfg not in scan_entry.watched_files:
            extra_files[cfg] = _lstat_file_optional(cfg)
    for path in (
        *resolved.locations.values(),
        *resolved.watched_files,
    ):
        if path not in scan_entry.watched_files and path not in extra_files:
            extra_files[path] = _lstat_file_optional(path)
    for path, observed_stamp in enrichment_watched_files.items():
        if path in scan_entry.watched_files:
            if scan_entry.watched_files[path] != observed_stamp:
                cacheable = False
            continue
        if path in extra_files:
            if extra_files[path] != observed_stamp:
                cacheable = False
            continue
        if _lstat_file_optional(path) != observed_stamp:
            cacheable = False
            continue
        extra_files[path] = observed_stamp
    return root_ancestors, extra_dirs, extra_racy_dir_names, extra_files, cacheable


def _has_dynamic_online_only(library: Library, locations: Mapping[str, Path]) -> bool:
    """Return True if any file was marked online_only without a cloud-offline stat flag."""
    for file in (
        *library["unlisted"],
        *library["unassigned"],
        *(item for person in library["people"] for item in person["files"]),
    ):
        if file.get("status") != "online_only":
            continue
        path = locations.get(file["id"])
        if path is None:
            return True
        try:
            if not is_cloud_offline(path.lstat()):
                return True
        except OSError:
            return True
    return False


def _current_ref_roots() -> tuple[str | None, str | None]:
    root = library_roots(None).root
    return (root, reference_genomes_dir(root)) if root else (None, None)


def _validate_darwin_availability(
    entry: _SnapshotCacheEntry,
) -> tuple[bool, frozenset[str]]:
    """Confirm cached ready and watched files still open without dataless eviction."""
    ready_by_path: dict[Path, str] = {}
    online_only_paths: set[Path] = set()
    for file in (
        *entry.library["unlisted"],
        *entry.library["unassigned"],
        *(item for person in entry.library["people"] for item in person["files"]),
    ):
        path = entry.locations.get(file["id"])
        if path is None:
            continue
        if file.get("status") == "online_only":
            online_only_paths.add(path)
        else:
            ready_by_path[path] = file["id"]

    expected_by_path: dict[Path, tuple[int, ...]] = {}
    for path, stamp in entry.scan_entry.watched_files.items():
        # Skip files already known to be cloud-offline so we never open placeholders.
        if path not in online_only_paths and not stamp[6]:
            expected_by_path[path] = stamp
    for path, opt_stamp in entry.extra_files.items():
        if opt_stamp is not None and path not in online_only_paths and not opt_stamp[6]:
            expected_by_path.setdefault(path, opt_stamp)

    open_flags = (
        os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    )
    evicted_ids: set[str] = set()
    all_ok = True
    for path, expected_stamp in expected_by_path.items():
        try:
            fd = os.open(os.fspath(path), open_flags)
            try:
                finfo = os.fstat(fd)
            finally:
                os.close(fd)
            if is_cloud_offline(finfo) or file_cache_stamp(finfo) != expected_stamp:
                all_ok = False
                continue
            with path.open("rb") as stream:
                pinfo = os.fstat(stream.fileno())
            if is_cloud_offline(pinfo) or file_cache_stamp(pinfo) != expected_stamp:
                all_ok = False
        except OSError as error:
            all_ok = False
            if (
                dataless_read_refused(error)
                and (file_id := ready_by_path.get(path)) is not None
            ):
                evicted_ids.add(file_id)
            elif not evicted_ids:
                return False, frozenset()
    return all_ok, frozenset(evicted_ids)


def _snapshot_cache_valid(
    entry: _SnapshotCacheEntry,
    guard: PathGuard,
    browse_guard: PathGuard,
    *,
    include_unlisted: bool,
    sex_state: tuple[int, bool, bool],
) -> tuple[bool, frozenset[str]]:
    if not stat_ctime_reliable():
        return False, frozenset()
    sex_rev, sex_has_done, sex_has_expired = sex_state
    if (
        sex_has_done
        or sex_has_expired
        or entry.sex_revision != sex_rev
        or entry.include_unlisted != include_unlisted
        or entry.guard_key != _guard_cache_key(guard)
        or entry.browse_key != _guard_cache_key(browse_guard)
        or entry.ref_roots != _current_ref_roots()
    ):
        return False, frozenset()
    if not _scan_cache_valid(entry.scan_entry, guard):
        return False, frozenset()
    for ancestor, expected_ancestor in entry.root_ancestors.items():
        if _lstat_dir_optional(ancestor) != expected_ancestor:
            return False, frozenset()
    for folder, expected in entry.extra_dirs.items():
        if _lstat_dir_optional(folder) != expected:
            return False, frozenset()
        if (expected_names := entry.extra_racy_dir_names.get(folder)) is not None:
            names: list[str] = []
            try:
                with os.scandir(folder) as listing:
                    for item in listing:
                        if len(names) >= _MAX_RACY_DIR_NAMES:
                            return False, frozenset()
                        names.append(item.name)
            except OSError:
                return False, frozenset()
            if frozenset(names) != expected_names:
                return False, frozenset()
    for file_path, expected_file in entry.extra_files.items():
        if _lstat_file_optional(file_path) != expected_file:
            return False, frozenset()
    if _darwin_availability_required():
        return _validate_darwin_availability(entry)
    return True, frozenset()


def _scan_cache_valid(entry: _ScanCacheEntry, guard: PathGuard) -> bool:
    if not stat_ctime_reliable():
        return False
    if entry.roots != guard.roots or entry.references != tuple(reference_roots()):
        return False
    if entry.racy_content_files:
        return False
    for folder, expected in entry.watched_dirs.items():
        try:
            actual: tuple[int, ...] | None = dir_cache_stamp(folder.lstat())
        except OSError:
            actual = None
        if actual != expected:
            return False
        if (expected_names := entry.racy_dir_names.get(folder)) is not None:
            names: list[str] = []
            try:
                with os.scandir(folder) as listing:
                    for item in listing:
                        if len(names) >= _MAX_RACY_DIR_NAMES:
                            return False
                        names.append(item.name)
            except OSError:
                return False
            if frozenset(names) != expected_names:
                return False
    for file_path, expected_file in entry.watched_files.items():
        try:
            actual_file = file_cache_stamp(file_path.lstat())
        except OSError:
            return False
        if actual_file != expected_file:
            return False
    return True


class AssignmentRequired(TypedDict):
    person: str
    name: str
    fingerprint: str


class Assignment(AssignmentRequired, total=False):
    location: str
    root: str
    path: str


class VisibilityRequired(TypedDict):
    location: str
    hidden: bool


class Visibility(VisibilityRequired, total=False):
    mygenomes: RemovedCatalogRecord
    primary: RemovedPrimaryRecord


class RegistrationReplay(LibraryRegistration):
    request: str


class PersonEdit(TypedDict, total=False):
    name: str
    note: str
    relationship: str
    created: Literal[True]
    first_tested: str
    primary: dict[str, str]
    removed: Literal[True]


@dataclass
class Registry:
    revision: str = ""
    assignments: dict[str, Assignment] = field(default_factory=dict)
    people: dict[str, PersonEdit] = field(default_factory=dict)
    visibility: dict[str, Visibility] = field(default_factory=dict)
    origins: dict[str, Origin] = field(default_factory=dict)
    registration: RegistrationReplay | None = None

    def is_hidden(self, file_id: str) -> bool:
        entry = self.visibility.get(file_id)
        return bool(entry and entry["hidden"])


def _not_found(subject: str) -> RequestError:
    return RequestError(404, "not_found", f"This {subject} is no longer available.")


def _limit() -> RequestError:
    return RequestError(409, "conflict", "This library has reached its edit limit.")


def _library_changed() -> RequestError:
    return RequestError(
        409, "library_changed", "The library changed. Refresh and review it again."
    )


def _find_person(library: Library, person_id: str) -> LibraryPerson | None:
    return next((item for item in library["people"] if item["id"] == person_id), None)


def _registration_values(value: object) -> dict[str, str]:
    if (
        not isinstance(value, dict)
        or set(value)
        not in (
            {"version", "file_version", "root", "path", "person_id"},
            {"version", "file_version", "root", "path", "name"},
        )
        or any(
            not isinstance(item, str) or not item or len(item) > 4096
            for item in value.values()
        )
        or not re.fullmatch(LIBRARY_VERSION_PATTERN, value["version"])
        or not re.fullmatch(LIBRARY_VERSION_PATTERN, value["file_version"])
    ):
        raise RequestError(400, "usage", "Invalid genome selection.")
    return cast("dict[str, str]", value)


class LibraryRegistry:
    def __init__(self, path: Path, *, mygenomes_root: Path | None = None) -> None:
        self.path = path
        if (
            mygenomes_root is not None
            and not is_disallowed_root_path(str(mygenomes_root))
            and not is_network_path(str(mygenomes_root))
        ):
            self.mygenomes_root: Path | None = canonical_dir(mygenomes_root)
        else:
            self.mygenomes_root = mygenomes_root
        self.lock = threading.Lock()
        self._scan_cache_lock = threading.Lock()
        self._cache_generation = 0
        self._scan_cache: _ScanCacheEntry | None = None
        self._snapshot_cache: dict[bool, _SnapshotCacheEntry] = {}
        self._folder_index = PersonFolderIndex()
        self.variant_verdicts = VariantVerdicts(
            path.with_name("library-variant-facts.json")
        )
        self._sex = LibrarySexScreen(path.parent / "library-sex-facts")

    def invalidate_cache(self) -> None:
        """Drop any cached directory scan and snapshot so the next read re-walks disk."""
        with self._scan_cache_lock:
            self._cache_generation += 1
            self._scan_cache = None
            self._snapshot_cache.clear()

    def _scan_entry(
        self, guard: PathGuard
    ) -> tuple[LibraryScan, _ScanCacheEntry | None]:
        with self._scan_cache_lock:
            gen = self._cache_generation
            entry = self._scan_cache
        if entry is not None and _scan_cache_valid(entry, guard):
            return _clone_scan(entry.scan), entry
        scanned = scan_library(guard)
        cached: _ScanCacheEntry | None = None
        if scanned.cacheable and stat_ctime_reliable():
            cached = _ScanCacheEntry(
                roots=guard.roots,
                references=scanned.reference_roots_used,
                scan=_clone_scan(scanned),
                watched_dirs=scanned.watched_dirs,
                watched_files=scanned.watched_files,
                racy_dir_names=scanned.racy_dir_names,
                racy_content_files=scanned.racy_content_files,
            )
            with self._scan_cache_lock:
                if self._cache_generation == gen:
                    self._scan_cache = cached
        return scanned, cached

    def _scan(self, guard: PathGuard) -> LibraryScan:
        scanned, _ = self._scan_entry(guard)
        return scanned

    def migrate_mygenomes(self) -> None:
        """One-time startup migration of legacy ``library.json`` entries into ``mygenomes_root``."""
        if self.mygenomes_root is None or not self.path.is_file():
            return
        with self.lock:
            try:
                registry = self._read()
                if migrate_registry_to_mygenomes(self.mygenomes_root, registry):
                    self._write(registry, registration=registry.registration)
                    self.invalidate_cache()
            except (OSError, ValueError, RequestError, WGSExtractError):
                pass

    def close(self) -> None:
        self._sex.close()

    def resolve_person_folder(
        self, person_id: str, guard: PathGuard
    ) -> tuple[Path, str] | None:
        """Resolve a person's scanned folder from the scope-bound snapshot index,
        rechecking filesystem safety and rescanning on miss, expiry, or change."""
        return self._folder_index.resolve(person_id, guard, scan=self._people_scan)

    def _people_scan(self, guard: PathGuard) -> LibraryScan:
        scanned = scan_library(guard)
        if self.mygenomes_root is not None:
            try:
                add_catalog_person_folders(self.mygenomes_root, scanned, guard)
            except WGSExtractError:
                pass
        return scanned

    def read_registry(self) -> Registry:
        """Return a consistent snapshot of the persisted registry."""
        with self.lock:
            return self._read()

    def _read(self) -> Registry:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return Registry()
        return self._decode(data)

    @staticmethod
    def _decode(data: object) -> Registry:
        if not isinstance(data, dict):
            raise ValueError("Invalid library registry.")
        if "revision" not in data:
            # Registration-only previews wrote the assignments directly at the top level.
            return Registry(assignments=data)
        raw_origins = data.get("origins", {})
        origins: dict[str, Origin] = (
            {
                key: value
                for key, value in raw_origins.items()
                if isinstance(key, str) and value in ("lab", "generated")
            }
            if isinstance(raw_origins, dict)
            else {}
        )
        return Registry(
            revision=data["revision"],
            assignments=data["assignments"],
            people=data["people"],
            visibility=data["visibility"],
            origins=origins,
            registration=data.get("registration"),
        )

    def preview_registry(self) -> Registry | None:
        # The comparison worker shares the atomically published registry, not
        # the HTTP process's lock. Never read unbounded local state.
        try:
            with self.path.open("rb") as stream:
                raw = stream.read(_PREVIEW_REGISTRY_LIMIT + 1)
            if len(raw) <= _PREVIEW_REGISTRY_LIMIT:
                return self._decode(json.loads(raw))
        except FileNotFoundError:
            return Registry()
        except (OSError, ValueError, KeyError, RecursionError):
            pass
        return None

    def _write(
        self,
        registry: Registry,
        *,
        registration: RegistrationReplay | None = None,
        revision: str | None = None,
    ) -> None:
        registry.revision = revision or uuid4().hex
        body: dict[str, object] = {
            "revision": registry.revision,
            "assignments": registry.assignments,
            "people": registry.people,
            "visibility": registry.visibility,
            "registration": registration,
        }
        if registry.origins:
            body["origins"] = registry.origins
        payload = encoded_json(body) + b"\n"
        # A restore can change JSON true to false when the path is outside the scan.
        restore_reserve = sum(entry["hidden"] for entry in registry.visibility.values())
        if len(payload) + restore_reserve > _PREVIEW_REGISTRY_LIMIT:
            raise _limit()
        atomic_write(self.path, payload)

    def _checkpoint(self, registry: Registry) -> Callable[[], None]:
        """Capture ``library.json`` (and ``registry``'s revision) as they are
        now; the returned callable puts those exact bytes back, or removes a
        file that didn't exist."""
        try:
            before: bytes | None = self.path.read_bytes()
        except FileNotFoundError:
            before = None
        revision = registry.revision

        def undo() -> None:
            if before is None:
                self.path.unlink(missing_ok=True)
            else:
                atomic_write(self.path, before)
            registry.revision = revision

        return undo

    @without_dataless_materialization()
    def snapshot(
        self,
        guard: PathGuard,
        browse_guard: PathGuard,
        *,
        include_unlisted: bool,
        results: Callable[[Collection[LibraryIdentity]], Iterable[LibraryResult]],
        coverage: Callable[
            [Collection[LibraryIdentity]], Mapping[LibraryIdentity, CoverageSummary]
        ]
        | None = None,
        active_sources: Mapping[SourceStamp, str] | None = None,
    ) -> Library:
        guard = canonical_library_scope(guard)
        with self._scan_cache_lock:
            cached_snapshot = self._snapshot_cache.get(include_unlisted)
        evicted_ids: frozenset[str] = frozenset()
        if cached_snapshot is not None:
            valid, evicted_ids = _snapshot_cache_valid(
                cached_snapshot,
                guard,
                browse_guard,
                include_unlisted=include_unlisted,
                sex_state=self._sex.state_token(cached_snapshot.sex_keys),
            )
            if valid:
                cloned = cast("Library", _clone_json(cached_snapshot.library))
                return apply_job_enrichment(
                    cloned,
                    cached_snapshot.identity_ids,
                    cached_snapshot.locations,
                    cached_snapshot.stamps,
                    cached_snapshot.registry_origins,
                    cached_snapshot.all_overlays,
                    include_unlisted=include_unlisted,
                    results=results,
                    coverage=coverage,
                    active_sources=active_sources,
                )
        with self._scan_cache_lock:
            gen = self._cache_generation
        scanned, scan_entry = self._scan_entry(guard)
        with self.lock:
            registry_stamp_before = _lstat_file_optional(self.path)
            registry = self._read()
            registry_stamp_after = _lstat_file_optional(self.path)
        mg_canon = (
            canonical_dir(self.mygenomes_root)
            if self.mygenomes_root is not None
            and not is_disallowed_root_path(str(self.mygenomes_root))
            and not is_network_path(str(self.mygenomes_root))
            else self.mygenomes_root
        )
        mg_stamp_before = _catalog_stamp(mg_canon) if mg_canon is not None else None
        resolved = self._resolve(scanned, registry, guard, browse_guard)
        self._folder_index.record(guard, scanned)
        library = self._combine(resolved, registry)
        ref_roots_before = _current_ref_roots()
        verdicts_stamp_before = _lstat_file_optional(self.variant_verdicts.path)
        sex_rev_before, _, _ = self._sex.state_token()
        enrichment_watched_files: WatchedFiles = {}
        enrichment_sex_keys: set[SexCacheKey] = set()
        static_library, identity_ids = enrich_static_snapshot(
            library,
            scanned,
            resolved,
            guard,
            browse_guard,
            include_unlisted=include_unlisted,
            variant_verdicts=self.variant_verdicts,
            sex=self._sex,
            assignments=registry.assignments,
            watched_files=enrichment_watched_files,
            sex_keys=enrichment_sex_keys,
            evicted_ids=evicted_ids,
        )
        sex_rev_after, sex_done_after, sex_expired_after = self._sex.state_token(
            enrichment_sex_keys
        )
        all_overlays = resolved.all_overlays()
        if (
            stat_ctime_reliable()
            and scan_entry is not None
            and not evicted_ids
            and not resolved.has_browse_only_external
            and not resolved.provenance_incomplete
            and not resolved.dynamic_online_only
            and not _has_pending_sex(static_library)
            and not _has_dynamic_online_only(static_library, resolved.locations)
            and sex_rev_after == sex_rev_before
            and not sex_done_after
            and not sex_expired_after
            and registry_stamp_before == registry_stamp_after
            and _lstat_file_optional(self.path) == registry_stamp_before
            and _lstat_file_optional(self.variant_verdicts.path)
            == verdicts_stamp_before
            and _current_ref_roots() == ref_roots_before
            and (mg_canon is None or _catalog_stamp(mg_canon) == mg_stamp_before)
            and _scan_cache_valid(scan_entry, guard)
        ):
            (
                root_ancestors,
                extra_dirs,
                extra_racy_dir_names,
                extra_files,
                watches_cacheable,
            ) = _collect_snapshot_watches(
                self.path,
                registry_stamp_before,
                self.variant_verdicts.path,
                verdicts_stamp_before,
                self.mygenomes_root,
                guard,
                browse_guard,
                scan_entry,
                resolved,
                enrichment_watched_files,
            )
            if watches_cacheable:
                snapshot_entry = _SnapshotCacheEntry(
                    guard_key=_guard_cache_key(guard),
                    browse_key=_guard_cache_key(browse_guard),
                    include_unlisted=include_unlisted,
                    ref_roots=ref_roots_before,
                    sex_revision=sex_rev_after,
                    sex_keys=frozenset(enrichment_sex_keys),
                    scan_entry=scan_entry,
                    root_ancestors=root_ancestors,
                    extra_dirs=extra_dirs,
                    extra_racy_dir_names=extra_racy_dir_names,
                    extra_files=extra_files,
                    library=cast("Library", _clone_json(static_library)),
                    identity_ids=identity_ids,
                    locations=resolved.locations.copy(),
                    stamps=resolved.stamps.copy(),
                    registry_origins=registry.origins.copy(),
                    all_overlays=all_overlays,
                )
                with self._scan_cache_lock:
                    if self._cache_generation == gen:
                        self._snapshot_cache[include_unlisted] = snapshot_entry
        return apply_job_enrichment(
            static_library,
            identity_ids,
            resolved.locations,
            resolved.stamps,
            registry.origins,
            all_overlays,
            include_unlisted=include_unlisted,
            results=results,
            coverage=coverage,
            active_sources=active_sources,
        )

    def _resolve(
        self,
        scanned: LibraryScan,
        registry: Registry,
        guard: PathGuard,
        browse_guard: PathGuard,
    ) -> ResolvedScan:
        return resolve_scan(
            scanned,
            registry,
            guard,
            browse_guard,
            set_assignment=self._set_assignment,
            mygenomes_root=self.mygenomes_root,
        )

    def _inventory_with_scan(
        self, registry: Registry, guard: PathGuard, browse_guard: PathGuard
    ) -> tuple[LibraryScan, ResolvedScan]:
        guard = canonical_library_scope(guard)
        scanned = self._scan(guard)
        resolved = self._resolve(scanned, registry, guard, browse_guard)
        self._folder_index.record(guard, scanned)
        return scanned, resolved

    def _inventory(
        self, registry: Registry, guard: PathGuard, browse_guard: PathGuard
    ) -> ResolvedScan:
        _, resolved = self._inventory_with_scan(registry, guard, browse_guard)
        return resolved

    def _combine(self, scanned: ResolvedScan, registry: Registry) -> Library:
        return combine_library(self.path, scanned, registry)

    def _revision(
        self,
        scanned: ResolvedScan,
        registry: Registry,
        guard: PathGuard,
        browse_guard: PathGuard,
        *,
        raw_scan: LibraryScan | None = None,
    ) -> str:
        """The library version after an edit, matching the next inventory.

        With shared My Genomes catalogs an edit rewrites catalogs whose main
        files, folder labels and people the checked scan only partly reflects,
        so the version comes from re-resolving the library under the lock.
        """
        if self.mygenomes_root is None:
            return self._combine(scanned, registry)["version"]
        if raw_scan is not None:
            guard = canonical_library_scope(guard)
            fresh = self._resolve(_clone_scan(raw_scan), registry, guard, browse_guard)
            return self._combine(fresh, registry)["version"]
        fresh = self._inventory(registry, guard, browse_guard)
        return self._combine(fresh, registry)["version"]

    def _checked(
        self, version: str, scanned: ResolvedScan, registry: Registry
    ) -> Library:
        library = self._combine(scanned, registry)
        if version != library["version"]:
            raise _library_changed()
        return library

    def known_state(
        self, guard: PathGuard, browse_guard: PathGuard
    ) -> tuple[dict[str, str], set[str], dict[str, list[str]]]:
        with self.lock:
            registry = self._read()
            scanned = self._inventory(registry, guard, browse_guard)
            library = self._combine(scanned, registry)
        assigned: dict[str, str] = {}
        people_by_name: dict[str, list[str]] = {}
        for person in library["people"]:
            people_by_name.setdefault(person["name"].casefold(), []).append(
                person["id"]
            )
            for file in person["files"]:
                assigned[file["id"]] = person["id"]
        unlisted = {file["id"] for file in library["unlisted"]}
        return assigned, unlisted, people_by_name

    def create_person(
        self,
        version: str,
        changes: PersonEdit,
        guard: PathGuard,
        browse_guard: PathGuard,
    ) -> LibraryPersonCreated:
        with self.lock:
            registry = self._read()
            raw, scanned = self._inventory_with_scan(registry, guard, browse_guard)
            self._checked(version, scanned, registry)
            if self.mygenomes_root is not None:
                try:
                    person_id = create_person_in_mygenomes(self.mygenomes_root, changes)
                except WGSExtractError as error:
                    raise catalog_error(error) from error
                self._write(registry)
                new_version = self._revision(
                    scanned, registry, guard, browse_guard, raw_scan=raw
                )
                self.invalidate_cache()
                return LibraryPersonCreated(
                    person_id=person_id,
                    version=new_version,
                )
            if len(registry.people) >= MAX_RECORDS:
                raise _limit()
            person_id = uuid4().hex
            entry: PersonEdit = {"name": changes["name"], "created": True}
            if note := changes.get("note"):
                entry["note"] = note
            if relationship := changes.get("relationship"):
                entry["relationship"] = relationship
            registry.people[person_id] = entry
            self._write(registry)
            self.invalidate_cache()
            return LibraryPersonCreated(
                person_id=person_id,
                version=self._revision(
                    scanned, registry, guard, browse_guard, raw_scan=raw
                ),
            )

    def edit_person(
        self,
        person_id: str,
        version: str,
        changes: PersonEdit,
        guard: PathGuard,
        browse_guard: PathGuard,
    ) -> LibraryRevision:
        with self.lock:
            registry = self._read()
            raw, scanned = self._inventory_with_scan(registry, guard, browse_guard)
            library = self._checked(version, scanned, registry)
            if not any(person["id"] == person_id for person in library["people"]):
                raise _not_found("person")
            if self._catalog_edit(person_id, changes, registry, scanned, guard):
                self._write(registry)
                refresh_mygenomes_overlays(scanned, [person_id], guard)
                new_version = self._revision(
                    scanned, registry, guard, browse_guard, raw_scan=raw
                )
                self.invalidate_cache()
                return {"version": new_version}
            if person_id not in registry.people and len(registry.people) >= MAX_RECORDS:
                raise _limit()
            registry.people.setdefault(person_id, {}).update(changes)
            commit_person_edit(
                person_id,
                changes,
                scanned,
                registry,
                guard,
                lambda: self._write(registry),
            )
            if changes.get("removed"):
                self._folder_index.evict(person_id)
            new_version = self._revision(
                scanned, registry, guard, browse_guard, raw_scan=raw
            )
            self.invalidate_cache()
            return {"version": new_version}

    def _catalog_edit(
        self,
        person_id: str,
        changes: PersonEdit,
        registry: Registry,
        scanned: ResolvedScan,
        guard: PathGuard,
    ) -> bool:
        """Apply a person edit to the shared My Genomes entry, if there is one."""
        if self.mygenomes_root is None:
            return False
        try:
            return apply_mygenomes_edit(
                self.mygenomes_root, person_id, changes, registry, scanned, guard
            )
        except WGSExtractError as error:
            raise catalog_error(error) from error

    def _destructive_blocker(self, scanned: ResolvedScan) -> RequestError | None:
        return destructive_removal_blocker(
            truncated=scanned.truncated,
            provenance_incomplete=scanned.provenance_incomplete,
            provenance_online_only=scanned.provenance_online_only,
        )

    def removable_outputs(
        self,
        person_id: str,
        guard: PathGuard,
        browse_guard: PathGuard,
        *,
        results: Callable[[Collection[LibraryIdentity]], Iterable[LibraryResult]]
        | None = None,
    ) -> LibraryRemovableOutputs:
        with self.lock:
            registry = self._read()
            scanned = self._inventory(registry, guard, browse_guard)
            library = self._combine(scanned, registry)
            person = _find_person(library, person_id)
            if person is None:
                raise _not_found("person")
            apply_job_origins(person, scanned, registry, results)
            items, sidecar_stamps = removable_outputs_plan(
                person["files"], scanned.locations, guard
            )
            return {
                "version": removable_outputs_version(
                    library["version"], person_id, sidecar_stamps
                ),
                "destructive_allowed": guard.allow_destructive
                and self._destructive_blocker(scanned) is None,
                "files": items,
            }

    def remove_person(
        self,
        person_id: str,
        version: str,
        guard: PathGuard,
        browse_guard: PathGuard,
        *,
        delete_outputs: bool = False,
        delete_file_ids: list[str] | None = None,
        results: Callable[[Collection[LibraryIdentity]], Iterable[LibraryResult]]
        | None = None,
    ) -> LibraryPersonRemoved:
        if delete_outputs and not guard.allow_destructive:
            raise RequestError(
                403,
                "destructive",
                "Deleting generated outputs requires enabling confirmed removals "
                "(serve --allow-destructive).",
            )
        with self.lock:
            registry = self._read()
            raw, scanned = self._inventory_with_scan(registry, guard, browse_guard)
            if delete_outputs:
                if blocker := self._destructive_blocker(scanned):
                    raise blocker
                library = self._combine(scanned, registry)
                person = _find_person(library, person_id)
                if person is None:
                    raise (
                        _not_found("person")
                        if version == library["version"]
                        else _library_changed()
                    )
                if not delete_file_ids:
                    raise RequestError(
                        400, "usage", "Specify the generated outputs to delete."
                    )
                apply_job_origins(person, scanned, registry, results)
                _, sidecar_stamps = removable_outputs_plan(
                    person["files"], scanned.locations, guard
                )
                expected_version = removable_outputs_version(
                    library["version"], person_id, sidecar_stamps
                )
                if version != expected_version:
                    raise _library_changed()
            else:
                library = self._checked(version, scanned, registry)
                person = _find_person(library, person_id)
                if person is None:
                    raise _not_found("person")
                sidecar_stamps = {}
            if person_id not in registry.people and len(registry.people) >= MAX_RECORDS:
                raise _limit()
            deleted: list[str] = []
            if delete_outputs:
                assert delete_file_ids is not None
                deleted = delete_verified_outputs(
                    delete_file_ids,
                    {file["id"]: file for file in person["files"]},
                    scanned.locations,
                    scanned.stamps,
                    guard,
                    expected_sidecars=sidecar_stamps,
                )
                paths = [scanned.locations[fid] for fid in delete_file_ids]
                sync_deleted_output_catalogs(person_id, paths, scanned, guard)
                for fid in delete_file_ids:
                    scanned.files.pop(fid, None)
                    scanned.stamps.pop(fid, None)
                    scanned.locations.pop(fid, None)
                    registry.assignments.pop(fid, None)
                    registry.visibility.pop(fid, None)
                    registry.origins.pop(fid, None)
            if not self._catalog_edit(
                person_id, {"removed": True}, registry, scanned, guard
            ):
                registry.people.setdefault(person_id, {})["removed"] = True
            self._write(registry)
            self._folder_index.evict(person_id)
            if delete_outputs:
                self.invalidate_cache()
                new_version = self._revision(
                    scanned, registry, guard, browse_guard, raw_scan=None
                )
            else:
                new_version = self._revision(
                    scanned, registry, guard, browse_guard, raw_scan=raw
                )
                self.invalidate_cache()
            receipt: LibraryPersonRemoved = {"version": new_version}
            if delete_outputs:
                receipt["deleted"] = deleted
            return receipt

    def set_primary(
        self,
        person_id: str,
        file_id: str,
        version: str,
        guard: PathGuard,
        browse_guard: PathGuard,
        *,
        mate_file_id: str | None = None,
    ) -> LibraryRevision:
        with self.lock:
            registry = self._read()
            raw, scanned = self._inventory_with_scan(registry, guard, browse_guard)
            library = self._checked(version, scanned, registry)
            update = mutate_primary(
                person_id,
                file_id,
                library,
                scanned,
                registry,
                MAX_RECORDS,
                mate_file_id=mate_file_id,
            )
            commit_primary_update(
                person_id,
                update,
                scanned,
                registry,
                guard,
                lambda: self._write(registry),
            )
            new_version = self._revision(
                scanned, registry, guard, browse_guard, raw_scan=raw
            )
            self.invalidate_cache()
            return {"version": new_version}

    def set_file_origins(
        self,
        file_ids: list[str],
        origin: Origin,
        version: str,
        guard: PathGuard,
        browse_guard: PathGuard,
    ) -> LibraryRevision:
        with self.lock, library_provenance_lock(self.path):
            registry = self._read()
            raw, scanned = self._inventory_with_scan(registry, guard, browse_guard)
            library = self._checked(version, scanned, registry)
            apply_origin_batch(
                file_ids,
                origin,
                library,
                scanned,
                registry,
                MAX_RECORDS,
                guard,
                lambda: self._write(registry),
            )
            new_version = self._revision(
                scanned, registry, guard, browse_guard, raw_scan=raw
            )
            self.invalidate_cache()
            return {"version": new_version}

    def set_visibility(
        self,
        file_id: str,
        version: str,
        listed: bool,
        guard: PathGuard,
        browse_guard: PathGuard,
    ) -> LibraryRevision:
        return self.set_visibility_batch(
            [file_id], version, listed, guard, browse_guard
        )

    def set_visibility_batch(
        self,
        file_ids: list[str],
        version: str,
        listed: bool,
        guard: PathGuard,
        browse_guard: PathGuard,
    ) -> LibraryRevision:
        with self.lock:
            registry = self._read()
            raw, scanned = self._inventory_with_scan(registry, guard, browse_guard)
            library = self._checked(version, scanned, registry)
            apply_visibility_batch(
                file_ids,
                listed,
                library,
                scanned,
                registry,
                MAX_RECORDS,
                guard,
                lambda: self._write(registry),
                registry_checkpoint=lambda: self._checkpoint(registry),
                mygenomes_root=self.mygenomes_root,
            )
            new_version = self._revision(
                scanned, registry, guard, browse_guard, raw_scan=raw
            )
            self.invalidate_cache()
            return {"version": new_version}

    def register(
        self, parameters: object, guard: PathGuard, browse_guard: PathGuard
    ) -> LibraryRegistration:
        data = _registration_values(parameters)
        selection = genome_selection(browse_guard, data["root"], data["path"])
        if selection.file_version != data["file_version"]:
            raise RequestError(
                409, "file_changed", "The genome file changed; choose it again."
            )
        file_id = _id(selection.path)
        person_id, name = data.get("person_id"), data.get("name", "").strip()
        if not person_id and (
            not name or len(data["name"]) > 120 or not name.isprintable()
        ):
            raise RequestError(
                400,
                "usage",
                "Choose a person or enter a name of at most 120 characters.",
            )
        with self.lock:
            registry = self._read()
            request_id = hashlib.sha256(encoded_json(data)).hexdigest()
            if (
                (saved := registry.registration)
                and saved["request"] == request_id
                and saved["file_id"] == file_id
            ):
                replay = LibraryRegistration(
                    person_id=saved["person_id"], file_id=file_id
                )
                if "version" in saved:
                    replay["version"] = saved["version"]
                return replay
            raw, scanned = self._inventory_with_scan(registry, guard, browse_guard)
            library = self._checked(data["version"], scanned, registry)
            if registry.is_hidden(file_id) or (
                scanned.catalog is not None and file_id in scanned.catalog.hidden
            ):
                raise RequestError(
                    409, "file_unlisted", "Restore this file before adding it."
                )
            existing_person: LibraryPerson | None = None
            if person_id:
                existing_person = _find_person(library, person_id)
                if not existing_person:
                    raise _not_found("person")
                name = existing_person["name"]
            elif self.mygenomes_root is None:
                person_id = uuid4().hex
            current_selection = genome_selection(
                browse_guard, data["root"], data["path"]
            )
            if (
                selection.fingerprint != current_selection.fingerprint
                or selection.file_version != current_selection.file_version
                or selection.path.parts != current_selection.path.parts
            ):
                raise RequestError(
                    409, "file_changed", "The genome file changed; choose it again."
                )
            if self.mygenomes_root is not None:
                try:
                    person_id, name = apply_mygenomes_registration(
                        self.mygenomes_root,
                        selection.path,
                        file_id,
                        person_id,
                        name,
                        existing_person,
                        registry,
                        scanned,
                    )
                except WGSExtractError as error:
                    raise catalog_error(error) from error
                refresh_mygenomes_overlays(scanned, [person_id], guard)
            else:
                assert person_id is not None
                assignment: Assignment = {
                    "person": person_id,
                    "name": name,
                    "fingerprint": selection.fingerprint,
                    "location": str(selection.path),
                }
                if selection.root.joinpath(*data["path"].split("/")) != selection.path:
                    assignment["root"] = data["root"]
                    assignment["path"] = data["path"]
                self._set_assignment(registry, scanned, file_id, assignment)
            # Derive the new version from the checked scan, not from a fresh scan
            # that could silently accept an unrelated filesystem change.
            stamp = file_stamp(selection.info)
            previous = scanned.files.get(file_id)
            file = (
                previous[0]
                if previous and scanned.stamps[file_id] == stamp
                else selection_file(file_id, selection)
            )
            scanned.names[person_id] = name
            scanned.files[file_id] = (file, person_id)
            scanned.stamps[file_id] = stamp
            scanned.locations[file_id] = selection.path
            extra_overlays = discover_source_overlays(
                [selection.path],
                [
                    *scanned.person_folders.values(),
                    *(ov.folder for ov in scanned.source_overlays.values()),
                ],
                guard,
                browse_guard,
                include_mygenomes=False,
            )
            scanned.source_overlays.update(extra_overlays.overlays)
            scanned.provenance_incomplete = (
                scanned.provenance_incomplete or extra_overlays.incomplete
            )
            scanned.provenance_online_only = (
                scanned.provenance_online_only or extra_overlays.online_only
            )
            revision = uuid4().hex
            registry.revision = revision
            receipt = LibraryRegistration(
                person_id=person_id,
                file_id=file_id,
                version=self._revision(
                    scanned, registry, guard, browse_guard, raw_scan=raw
                ),
            )
            self._write(
                registry,
                registration={**receipt, "request": request_id},
                revision=revision,
            )
            self.invalidate_cache()
        return receipt

    @staticmethod
    def _set_assignment(
        registry: Registry, scanned: ResolvedScan, file_id: str, assignment: Assignment
    ) -> None:
        for alias in scanned.aliases.get(file_id, set()):
            if alias != file_id:
                del registry.assignments[alias]
        if (
            file_id not in registry.assignments
            and len(registry.assignments) >= MAX_RECORDS
        ):
            raise _limit()
        registry.assignments[file_id] = assignment

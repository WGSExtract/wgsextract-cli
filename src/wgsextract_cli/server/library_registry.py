"""Server-local assignments and display preferences; source folders stay untouched."""

import hashlib
import json
import re
import threading
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, TypedDict, cast
from uuid import uuid4

from wgsextract_cli.core.atomic_output import atomic_write
from wgsextract_cli.core.mygenomes.catalog import path_key
from wgsextract_cli.core.mygenomes.files import Origin

from .library import LibraryScan, _id, file_stamp, scan_library
from .library_active import SourceStamp
from .library_browse import canonical_library_scope, genome_selection
from .library_folder_index import PersonFolderIndex
from .library_lineage import LibraryIdentity, LibraryResult
from .library_metadata import (
    RemovedCatalogRecord,
    RemovedPrimaryRecord,
    apply_job_origins,
    clear_synced_person_override,
    delete_verified_outputs,
    mutate_origins,
    mutate_primary,
    mutate_visibility_batch,
    refresh_mygenomes_overlays,
    removable_outputs_plan,
    removable_outputs_version,
    sync_mygenomes_origins,
    sync_mygenomes_person,
    sync_mygenomes_primary,
    sync_mygenomes_remove_files,
    sync_mygenomes_restore_files,
)
from .library_sex import LibrarySexScreen
from .library_snapshot import (
    Location as Location,
)
from .library_snapshot import (
    ResolvedScan as ResolvedScan,
)
from .library_snapshot import (
    combine_library,
    encoded_json,
    enrich_snapshot,
    resolve_scan,
    selection_file,
)
from .library_variant_facts import VariantVerdicts
from .operations import PathGuard, RequestError
from .transport import (
    LIBRARY_VERSION_PATTERN,
    CoverageSummary,
    Library,
    LibraryPersonCreated,
    LibraryPersonRemoved,
    LibraryRegistration,
    LibraryRemovableOutputs,
    LibraryRevision,
)

MAX_RECORDS = 2_000
_PREVIEW_REGISTRY_LIMIT = 4 << 20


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
    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = threading.Lock()
        self._folder_index = PersonFolderIndex()
        self.variant_verdicts = VariantVerdicts(
            path.with_name("library-variant-facts.json")
        )
        self._sex = LibrarySexScreen(path.parent / "library-sex-facts")

    def close(self) -> None:
        self._sex.close()

    def resolve_person_folder(
        self, person_id: str, guard: PathGuard
    ) -> tuple[Path, str] | None:
        """Resolve a person's scanned folder from the scope-bound snapshot index,
        rechecking filesystem safety and rescanning on miss, expiry, or change."""
        return self._folder_index.resolve(person_id, guard, scan=scan_library)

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
        scanned = scan_library(guard)
        self._folder_index.record(guard, scanned)
        with self.lock:
            registry = self._read()
        resolved = self._resolve(scanned, registry, guard, browse_guard)
        library = self._combine(resolved, registry)
        return enrich_snapshot(
            library,
            scanned,
            resolved,
            registry,
            guard,
            browse_guard,
            include_unlisted=include_unlisted,
            variant_verdicts=self.variant_verdicts,
            sex=self._sex,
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
        )

    def _inventory(
        self, registry: Registry, guard: PathGuard, browse_guard: PathGuard
    ) -> ResolvedScan:
        guard = canonical_library_scope(guard)
        scanned = scan_library(guard)
        self._folder_index.record(guard, scanned)
        return self._resolve(scanned, registry, guard, browse_guard)

    def _combine(self, scanned: ResolvedScan, registry: Registry) -> Library:
        return combine_library(self.path, scanned, registry)

    def _checked(
        self, version: str, scanned: ResolvedScan, registry: Registry
    ) -> Library:
        library = self._combine(scanned, registry)
        if version != library["version"]:
            raise RequestError(
                409,
                "library_changed",
                "The library changed. Refresh and review it again.",
            )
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
            scanned = self._inventory(registry, guard, browse_guard)
            self._checked(version, scanned, registry)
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
            return LibraryPersonCreated(
                person_id=person_id,
                version=self._combine(scanned, registry)["version"],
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
            scanned = self._inventory(registry, guard, browse_guard)
            library = self._checked(version, scanned, registry)
            if not any(person["id"] == person_id for person in library["people"]):
                raise _not_found("person")
            if person_id not in registry.people and len(registry.people) >= MAX_RECORDS:
                raise _limit()
            registry.people.setdefault(person_id, {}).update(changes)
            if "name" in changes or "first_tested" in changes:
                synced = sync_mygenomes_person(
                    scanned.person_folders.get(person_id),
                    guard,
                    name=changes.get("name"),
                    first_tested=changes.get("first_tested"),
                )
                refresh_mygenomes_overlays(scanned, [person_id], guard)
                if (
                    synced
                    and "first_tested" in changes
                    and person_id in scanned.overlays
                ):
                    clear_synced_person_override(registry, person_id, "first_tested")
            self._write(registry)
            if changes.get("removed"):
                self._folder_index.evict(person_id)
            return {"version": self._combine(scanned, registry)["version"]}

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
            person = next(
                (item for item in library["people"] if item["id"] == person_id), None
            )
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
                "destructive_allowed": guard.allow_destructive,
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
        with self.lock:
            registry = self._read()
            scanned = self._inventory(registry, guard, browse_guard)
            if delete_outputs:
                library = self._combine(scanned, registry)
                person = next(
                    (item for item in library["people"] if item["id"] == person_id),
                    None,
                )
                if person is None:
                    if version == library["version"]:
                        raise _not_found("person")
                    raise RequestError(
                        409,
                        "library_changed",
                        "The library changed. Refresh and review it again.",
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
                    raise RequestError(
                        409,
                        "library_changed",
                        "The library changed. Refresh and review it again.",
                    )
            else:
                library = self._checked(version, scanned, registry)
                person = next(
                    (item for item in library["people"] if item["id"] == person_id),
                    None,
                )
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
                folder = scanned.person_folders.get(person_id)
                paths = [scanned.locations[fid] for fid in delete_file_ids]
                sync_mygenomes_remove_files(folder, guard, paths, best_effort=True)
                refresh_mygenomes_overlays(scanned, [person_id], guard)
                for fid in delete_file_ids:
                    scanned.files.pop(fid, None)
                    scanned.stamps.pop(fid, None)
                    scanned.locations.pop(fid, None)
                    registry.assignments.pop(fid, None)
                    registry.visibility.pop(fid, None)
                    registry.origins.pop(fid, None)
            registry.people.setdefault(person_id, {})["removed"] = True
            self._write(registry)
            self._folder_index.evict(person_id)
            receipt: LibraryPersonRemoved = {
                "version": self._combine(scanned, registry)["version"]
            }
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
            scanned = self._inventory(registry, guard, browse_guard)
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
            synced = sync_mygenomes_primary(
                scanned.person_folders.get(person_id), guard, update
            )
            refresh_mygenomes_overlays(scanned, [person_id], guard)
            if synced and person_id in scanned.overlays:
                clear_synced_person_override(registry, person_id, "primary")
            self._write(registry)
            return {"version": self._combine(scanned, registry)["version"]}

    def set_file_origins(
        self,
        file_ids: list[str],
        origin: Origin,
        version: str,
        guard: PathGuard,
        browse_guard: PathGuard,
    ) -> LibraryRevision:
        with self.lock:
            registry = self._read()
            scanned = self._inventory(registry, guard, browse_guard)
            library = self._checked(version, scanned, registry)
            by_person = mutate_origins(
                file_ids, origin, library, scanned, registry, MAX_RECORDS
            )
            for pid, updates in by_person.items():
                sync_mygenomes_origins(scanned.person_folders.get(pid), guard, updates)
            refresh_mygenomes_overlays(scanned, by_person.keys(), guard)
            for fid in file_ids:
                owner_id = scanned.files.get(fid, (None, None))[1]
                overlay = (
                    scanned.overlays.get(owner_id) if owner_id is not None else None
                )
                if (
                    overlay is not None
                    and overlay.origin_by_path.get(path_key(scanned.locations[fid]))
                    == origin
                ):
                    registry.origins.pop(fid, None)
            self._write(registry)
            return {"version": self._combine(scanned, registry)["version"]}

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
            scanned = self._inventory(registry, guard, browse_guard)
            library = self._checked(version, scanned, registry)
            unlisted_by_person, restored_by_person = mutate_visibility_batch(
                file_ids, listed, library, scanned, registry, MAX_RECORDS, guard
            )
            if not listed:
                for pid, paths in unlisted_by_person.items():
                    sync_mygenomes_remove_files(
                        scanned.person_folders.get(pid), guard, paths
                    )
                refresh_mygenomes_overlays(scanned, unlisted_by_person.keys(), guard)
                self._write(registry)
            else:
                synced_pids = [
                    pid
                    for pid, restores in restored_by_person.items()
                    if sync_mygenomes_restore_files(
                        scanned.person_folders.get(pid), guard, restores
                    )
                ]
                refresh_mygenomes_overlays(scanned, restored_by_person.keys(), guard)
                for pid in synced_pids:
                    if pid in scanned.overlays:
                        clear_synced_person_override(registry, pid, "primary")
                self._write(registry)
            return {"version": self._combine(scanned, registry)["version"]}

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
            scanned = self._inventory(registry, guard, browse_guard)
            library = self._checked(data["version"], scanned, registry)
            if registry.is_hidden(file_id):
                raise RequestError(
                    409, "file_unlisted", "Restore this file before adding it."
                )
            if person_id:
                person = next(
                    (
                        person
                        for person in library["people"]
                        if person["id"] == person_id
                    ),
                    None,
                )
                if not person:
                    raise _not_found("person")
                name = person["name"]
            else:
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
            self._set_assignment(
                registry,
                scanned,
                file_id,
                {
                    "person": person_id,
                    "name": name,
                    "fingerprint": selection.fingerprint,
                    "location": str(selection.path),
                },
            )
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
            revision = uuid4().hex
            registry.revision = revision
            receipt = LibraryRegistration(
                person_id=person_id,
                file_id=file_id,
                version=self._combine(scanned, registry)["version"],
            )
            self._write(
                registry,
                registration={**receipt, "request": request_id},
                revision=revision,
            )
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

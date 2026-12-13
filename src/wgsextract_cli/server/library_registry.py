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
from wgsextract_cli.core.folder_scope import is_disallowed_root_path, is_network_path
from wgsextract_cli.core.mygenomes.files import Origin
from wgsextract_cli.core.utils import WGSExtractError

from .library import LibraryScan, _id, file_stamp, scan_library
from .library_active import SourceStamp
from .library_browse import canonical_library_scope, genome_selection
from .library_folder_index import PersonFolderIndex
from .library_lineage import LibraryIdentity, LibraryResult
from .library_metadata import (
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
from .library_mygenomes import add_catalog_person_folders, canonical_dir
from .library_mygenomes_writes import (
    apply_mygenomes_edit,
    apply_mygenomes_registration,
    catalog_error,
    create_person_in_mygenomes,
    migrate_registry_to_mygenomes,
)
from .library_origin_edits import apply_origin_batch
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
    LibraryPerson,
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
        self._folder_index = PersonFolderIndex()
        self.variant_verdicts = VariantVerdicts(
            path.with_name("library-variant-facts.json")
        )
        self._sex = LibrarySexScreen(path.parent / "library-sex-facts")

    def migrate_mygenomes(self) -> None:
        """One-time startup migration of legacy ``library.json`` entries into ``mygenomes_root``."""
        if self.mygenomes_root is None or not self.path.is_file():
            return
        with self.lock:
            try:
                registry = self._read()
                if migrate_registry_to_mygenomes(self.mygenomes_root, registry):
                    self._write(registry, registration=registry.registration)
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
        with self.lock:
            registry = self._read()
        resolved = self._resolve(scanned, registry, guard, browse_guard)
        self._folder_index.record(guard, scanned)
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
            mygenomes_root=self.mygenomes_root,
        )

    def _inventory(
        self, registry: Registry, guard: PathGuard, browse_guard: PathGuard
    ) -> ResolvedScan:
        guard = canonical_library_scope(guard)
        scanned = scan_library(guard)
        resolved = self._resolve(scanned, registry, guard, browse_guard)
        self._folder_index.record(guard, scanned)
        return resolved

    def _combine(self, scanned: ResolvedScan, registry: Registry) -> Library:
        return combine_library(self.path, scanned, registry)

    def _revision(
        self,
        scanned: ResolvedScan,
        registry: Registry,
        guard: PathGuard,
        browse_guard: PathGuard,
    ) -> str:
        """The library version after an edit, matching the next inventory.

        With shared My Genomes catalogs an edit rewrites catalogs whose main
        files, folder labels and people the checked scan only partly reflects,
        so the version comes from reading the library again under the lock.
        """
        if self.mygenomes_root is None:
            return self._combine(scanned, registry)["version"]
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
            scanned = self._inventory(registry, guard, browse_guard)
            self._checked(version, scanned, registry)
            if self.mygenomes_root is not None:
                try:
                    person_id = create_person_in_mygenomes(self.mygenomes_root, changes)
                except WGSExtractError as error:
                    raise catalog_error(error) from error
                self._write(registry)
                scanned = self._inventory(registry, guard, browse_guard)
                return LibraryPersonCreated(
                    person_id=person_id,
                    version=self._revision(scanned, registry, guard, browse_guard),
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
            return LibraryPersonCreated(
                person_id=person_id,
                version=self._revision(scanned, registry, guard, browse_guard),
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
            if self._catalog_edit(person_id, changes, registry, scanned, guard):
                self._write(registry)
                refresh_mygenomes_overlays(scanned, [person_id], guard)
                return {
                    "version": self._revision(scanned, registry, guard, browse_guard)
                }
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
            return {"version": self._revision(scanned, registry, guard, browse_guard)}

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
            scanned = self._inventory(registry, guard, browse_guard)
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
            receipt: LibraryPersonRemoved = {
                "version": self._revision(scanned, registry, guard, browse_guard)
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
            commit_primary_update(
                person_id,
                update,
                scanned,
                registry,
                guard,
                lambda: self._write(registry),
            )
            return {"version": self._revision(scanned, registry, guard, browse_guard)}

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
            return {"version": self._revision(scanned, registry, guard, browse_guard)}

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
            return {"version": self._revision(scanned, registry, guard, browse_guard)}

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
                version=self._revision(scanned, registry, guard, browse_guard),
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

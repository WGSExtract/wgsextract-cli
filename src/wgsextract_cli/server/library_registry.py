"""Server-local assignments and display preferences; source folders stay untouched."""

import hashlib
import json
import re
import threading
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import Literal, TypedDict, cast
from uuid import uuid4

from wgsextract_cli.core.atomic_output import atomic_write
from wgsextract_cli.core.mygenomes.catalog import path_key
from wgsextract_cli.core.mygenomes.files import Origin
from wgsextract_cli.core.person_photo import detect_person_photo
from wgsextract_cli.core.ref_library.resolver import library_roots

from .catalog_sizes import catalog_sizes
from .library import LibraryScan, _id, file_order, file_stamp, scan_library
from .library_active import SourceStamp
from .library_browse import GenomeSelection, canonical_library_scope, genome_selection
from .library_folder_index import PersonFolderIndex
from .library_lineage import LibraryIdentity, LibraryResult, relate_library
from .library_metadata import (
    MyGenomesOverlay,
    RemovedCatalogRecord,
    RemovedPrimaryRecord,
    apply_job_origins,
    apply_primary_marks,
    clear_synced_person_override,
    delete_verified_outputs,
    effective_origin,
    mutate_origins,
    mutate_primary,
    mutate_visibility_batch,
    read_mygenomes_overlay,
    refresh_mygenomes_overlays,
    removable_outputs_plan,
    removable_outputs_version,
    sync_mygenomes_origins,
    sync_mygenomes_person,
    sync_mygenomes_primary,
    sync_mygenomes_remove_files,
    sync_mygenomes_restore_files,
)
from .library_readiness import add_readiness
from .library_sex import LibrarySexScreen, LibrarySexSnapshot, summarize_person_sex
from .library_variant_facts import VariantVerdicts
from .library_variant_sources import VariantHeader, relate_variant_sources
from .library_vcf_copies import relate_vcf_copies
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
    LibrarySelection,
)

MAX_RECORDS = 2_000
_PREVIEW_REGISTRY_LIMIT = 4 << 20


class Location(TypedDict):
    root: str
    path: str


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


@dataclass
class ResolvedScan:
    names: dict[str, str]
    files: dict[str, tuple[LibraryFile, str | None]]
    stamps: dict[str, tuple[int, ...]]
    locations: dict[str, Path]
    aliases: dict[str, set[str]]
    visibility_only: set[str]
    truncated: bool
    person_folders: dict[str, Path] = field(default_factory=dict)
    overlays: dict[str, MyGenomesOverlay] = field(default_factory=dict)


def _encoded(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def _assignment_selection(
    path: Path,
    stamp: tuple[int, ...],
    scope: PathGuard,
    roots: list[tuple[Path, Path]],
) -> LibrarySelection | None:
    for root, actual in roots:
        if not path.is_relative_to(actual):
            continue
        root_id = _id(root)
        relative = path.relative_to(actual).as_posix()
        try:
            chosen = genome_selection(scope, root_id, relative)
        except RequestError:
            continue
        if chosen.path == path and file_stamp(chosen.info) == stamp:
            return LibrarySelection(
                root=root_id, path=relative, file_version=chosen.file_version
            )
    return None


def _location(root: Path, path: Path) -> Location:
    return {"root": _id(root), "path": path.relative_to(root).as_posix()}


def _resolve_path(
    path: Path, *scopes: PathGuard, allow_online_only: bool = False
) -> GenomeSelection:
    candidates = sorted(
        (
            (root, scope)
            for scope in scopes
            for root in scope.roots
            if path.parts[: len(root.parts)] == root.parts
        ),
        key=lambda item: len(item[0].parts),
        reverse=True,
    )
    if not candidates:
        raise _not_found("file")
    root, scope = candidates[0]
    location = _location(root, path)
    return genome_selection(
        scope,
        location["root"],
        location["path"],
        durable=True,
        allow_online_only=allow_online_only,
    )


def _selection_file(file_id: str, chosen: GenomeSelection) -> LibraryFile:
    return LibraryFile(
        id=file_id,
        name=chosen.path.name,
        kind=chosen.kind,
        status="online_only" if chosen.online_only else "ready",
        size_bytes=chosen.info.st_size,
    )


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
        payload = _encoded(body) + b"\n"
        # A restore can change JSON true to false when the path is outside the scan.
        restore_reserve = sum(entry["hidden"] for entry in registry.visibility.values())
        if len(payload) + restore_reserve > _PREVIEW_REGISTRY_LIMIT:
            raise _limit()
        atomic_write(self.path, payload)

    def _attach_person_folders(
        self,
        people: list[LibraryPerson],
        scanned: LibraryScan,
        guard: PathGuard,
        *,
        include_unlisted: bool,
    ) -> None:
        for person in people:
            if found := scanned.person_folders.get(person["id"]):
                owner, root = found
                person["folder"] = PurePath(
                    root.name, owner.relative_to(root)
                ).as_posix()
                if include_unlisted:
                    person["location"] = str(owner)
                if photo := detect_person_photo(
                    owner, person_name=person["name"], allowed=guard.allows
                ):
                    person["avatar"] = photo.to_wire()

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
        if not include_unlisted:
            library["unlisted"] = []
        self._attach_person_folders(
            library["people"], scanned, guard, include_unlisted=include_unlisted
        )
        identities: dict[LibraryIdentity, LibraryFile] = {}
        variant_headers: dict[str, VariantHeader] = {}
        browse_scope = canonical_library_scope(browse_guard)
        ref_root = library_roots(None).root
        sizes = catalog_sizes(ref_root, guard)
        hidden = {file["id"] for file in library["unlisted"]}
        sex_snapshot = LibrarySexSnapshot()
        for file in (
            *library["unlisted"],
            *library["unassigned"],
            *(file for person in library["people"] for file in person["files"]),
        ):
            path = resolved.locations[file["id"]]
            stamp = resolved.stamps[file["id"]]
            if identity := LibraryIdentity.from_stamp(path, stamp):
                identities[identity] = file
            if include_unlisted:
                file["location"] = str(path)
            listed = file["id"] not in hidden
            if file["status"] == "online_only":
                if include_unlisted and listed:
                    file["generation"] = hashlib.sha256(
                        _encoded([file["id"], stamp])
                    ).hexdigest()
                continue
            if not listed and file["kind"] in {"VCF", "gVCF"}:
                continue
            variant = add_readiness(
                file,
                path,
                stamp,
                guard,
                browse_scope,
                variant_verdicts=self.variant_verdicts,
                ref_root=ref_root,
                sizes=sizes,
            )
            if listed:
                self._sex.add(
                    file,
                    path,
                    stamp,
                    guard,
                    browse_scope,
                    snapshot=sex_snapshot,
                    scanned_workspace=scanned.workspaces.get(file["id"]),
                )
            if variant and include_unlisted:
                variant_headers[file["id"]] = variant
            if include_unlisted:
                if listed:
                    file["generation"] = hashlib.sha256(
                        _encoded([file["id"], stamp])
                    ).hexdigest()
                if active_sources and (job := active_sources.get((path, stamp))):
                    file["active_job"] = job
        self._sex.finish(sex_snapshot)
        if coverage is not None:
            alignments = {
                identity: file
                for identity, file in identities.items()
                if file["kind"] in {"BAM", "CRAM"}
                and file["id"] not in hidden
                and file["status"] != "online_only"
            }
            for identity, summary in coverage(alignments.keys()).items():
                file = alignments[identity]
                file["coverage"] = summary
                file["depth"] = summary["mean_depth"]
                if summary.get("depth_method") == "sampled_windows":
                    file["depth_estimated"] = True
                else:
                    file.pop("depth_estimated", None)
        if include_unlisted:
            relate_variant_sources(library["people"], variant_headers)
            roots = sorted(
                (
                    (root, canonical_library_scope(PathGuard([root])).roots[0])
                    for root in browse_guard.roots
                ),
                key=lambda pair: -len(pair[1].parts),
            )
            for file in (
                *library["unassigned"],
                *(file for person in library["people"] for file in person["files"]),
            ):
                if file["status"] == "online_only":
                    continue
                path = resolved.locations[file["id"]]
                if selection := _assignment_selection(
                    path, resolved.stamps[file["id"]], browse_guard, roots
                ):
                    file["selection"] = selection
        for person in library["people"]:
            summarize_person_sex(person)
        exact_copies = relate_library(identities, results(identities.keys()))
        for person in library["people"]:
            overlay = resolved.overlays.get(person["id"])
            for file in person["files"]:
                if (
                    file.get("job")
                    and file["id"] not in registry.origins
                    and not (
                        overlay
                        and overlay.origin_by_path.get(
                            path_key(resolved.locations[file["id"]])
                        )
                        == "lab"
                    )
                ):
                    file["origin"] = "generated"
        for group in (
            library["unassigned"],
            *(person["files"] for person in library["people"]),
        ):
            relate_vcf_copies(group, resolved.locations, resolved.stamps, exact_copies)
        return library

    def _resolve(
        self,
        scanned: LibraryScan,
        registry: Registry,
        guard: PathGuard,
        browse_guard: PathGuard,
    ) -> ResolvedScan:
        names = {person["id"]: person["name"] for person in scanned.people}
        files: dict[str, tuple[LibraryFile, str | None]] = {
            file["id"]: (file, person["id"])
            for person in scanned.people
            for file in person["files"]
        }
        files.update((file["id"], (file, None)) for file in scanned.unassigned)
        stamps = scanned.stamps.copy()
        locations = scanned.locations.copy()
        aliases: dict[str, set[str]] = {}
        assigned: set[str] = set()
        migrated: dict[str, Assignment] = {}
        durable_browse = canonical_library_scope(browse_guard)
        for stored_id, assignment in registry.assignments.items():
            try:
                chosen = (
                    _resolve_path(
                        Path(absolute), durable_browse, allow_online_only=True
                    )
                    if (absolute := assignment.get("location")) is not None
                    else genome_selection(
                        browse_guard,
                        assignment["root"],
                        assignment["path"],
                        allow_online_only=True,
                    )
                )
                file_id = _id(chosen.path)
                if file_id != stored_id and (
                    absolute is not None
                    or _id(chosen.root / assignment["path"]) != stored_id
                ):
                    continue
                aliases.setdefault(file_id, set()).add(stored_id)
                if (
                    not chosen.online_only
                    and chosen.fingerprint != assignment.get("fingerprint")
                ) or (file_id != stored_id and file_id in assigned):
                    continue
                stamp = file_stamp(chosen.info)
                previous = files.get(file_id)
                file = (
                    previous[0]
                    if previous and stamps[file_id] == stamp
                    else _selection_file(file_id, chosen)
                )
                person_id = assignment["person"]
                names.setdefault(person_id, assignment["name"])
                files[file_id] = (file, person_id)
                stamps[file_id] = stamp
                locations[file_id] = chosen.path
                assigned.add(file_id)
                if absolute is None and not chosen.online_only:
                    migrated[file_id] = {
                        "person": person_id,
                        "name": assignment["name"],
                        "fingerprint": chosen.fingerprint,
                        "location": str(chosen.path),
                    }
                else:
                    migrated.pop(file_id, None)
            except (OSError, RequestError):
                continue

        visibility_only: set[str] = set()
        for file_id, entry in registry.visibility.items():
            if file_id in files:
                continue
            try:
                chosen = _resolve_path(
                    Path(entry["location"]),
                    guard,
                    durable_browse,
                    allow_online_only=True,
                )
                if _id(chosen.path) != file_id:
                    continue
                files[file_id] = (_selection_file(file_id, chosen), None)
                stamps[file_id] = file_stamp(chosen.info)
                locations[file_id] = chosen.path
                visibility_only.add(file_id)
            except (OSError, RequestError):
                continue
        person_folders = {
            pid: folder for pid, (folder, _root) in scanned.person_folders.items()
        }
        overlays: dict[str, MyGenomesOverlay] = {}
        for pid, folder in person_folders.items():
            if overlay := read_mygenomes_overlay(folder, guard):
                overlays[pid] = overlay
        resolved = ResolvedScan(
            names,
            files,
            stamps,
            locations,
            aliases,
            visibility_only,
            scanned.truncated,
            person_folders=person_folders,
            overlays=overlays,
        )
        for file_id, assignment in migrated.items():
            self._set_assignment(registry, resolved, file_id, assignment)
            resolved.aliases.pop(file_id, None)
        return resolved

    def _inventory(
        self, registry: Registry, guard: PathGuard, browse_guard: PathGuard
    ) -> ResolvedScan:
        guard = canonical_library_scope(guard)
        scanned = scan_library(guard)
        self._folder_index.record(guard, scanned)
        return self._resolve(scanned, registry, guard, browse_guard)

    def _combine(self, scanned: ResolvedScan, registry: Registry) -> Library:
        people: dict[str, LibraryPerson] = {}
        unassigned: list[LibraryFile] = []
        unlisted: list[LibraryFile] = []
        for file, person_id in scanned.files.values():
            overlay = scanned.overlays.get(person_id) if person_id is not None else None
            file["origin"] = effective_origin(
                file["id"],
                scanned.locations[file["id"]],
                registry.origins,
                overlay,
            )
            file.pop("primary", None)
            hidden = registry.is_hidden(file["id"])
            if hidden:
                unlisted.append(file)
            edit = registry.people.get(person_id, {}) if person_id is not None else {}
            if person_id is None or edit.get("removed"):
                if not hidden:
                    unassigned.append(file)
                continue
            if person_id not in people:
                person = LibraryPerson(
                    id=person_id,
                    name=edit.get("name", scanned.names[person_id]),
                    files=[],
                )
                if note := edit.get("note"):
                    person["note"] = note
                if relationship := edit.get("relationship"):
                    person["relationship"] = relationship
                first_tested = (
                    edit["first_tested"]
                    if "first_tested" in edit
                    else (overlay.first_tested if overlay else "")
                )
                if first_tested:
                    person["first_tested"] = first_tested
                people[person_id] = person
            if not hidden:
                people[person_id]["files"].append(file)
        for person_id, edit in registry.people.items():
            if (
                person_id in people
                or not edit.get("created")
                or edit.get("removed")
                or not (name := edit.get("name", "").strip())
            ):
                continue
            person = LibraryPerson(id=person_id, name=name, files=[])
            if note := edit.get("note"):
                person["note"] = note
            if relationship := edit.get("relationship"):
                person["relationship"] = relationship
            if first_tested := edit.get("first_tested"):
                person["first_tested"] = first_tested
            people[person_id] = person
        for person_id, person in people.items():
            person["files"].sort(key=file_order)
            apply_primary_marks(person, person_id, scanned, registry)
        # Cover both registry edits and an inventory change under the same opaque token.
        library = Library(
            people=sorted(
                people.values(), key=lambda p: (p["name"].casefold(), p["id"])
            ),
            unassigned=sorted(unassigned, key=file_order),
            unlisted=sorted(unlisted, key=file_order),
            truncated=scanned.truncated,
            version="",
        )
        library["version"] = hashlib.sha256(
            _encoded([_id(self.path), registry.revision, library, scanned.stamps])
        ).hexdigest()
        return library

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
            if changes.get("removed"):
                self._folder_index.evict(person_id)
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
            request_id = hashlib.sha256(_encoded(data)).hexdigest()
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
                else _selection_file(file_id, selection)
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

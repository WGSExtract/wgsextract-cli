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
from wgsextract_cli.core.ref_library.resolver import library_roots

from .catalog_sizes import catalog_sizes
from .library import LibraryScan, _id, file_order, file_stamp, scan_library
from .library_active import SourceStamp
from .library_browse import GenomeSelection, canonical_library_scope, genome_selection
from .library_lineage import LibraryIdentity, LibraryResult, relate_library
from .library_mygenomes import (
    CatalogSnapshot,
    apply_mygenomes_edit,
    apply_mygenomes_registration,
    migrate_registry_to_mygenomes,
    overlay_mygenomes,
    set_visibility_in_mygenomes,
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
    LibraryRegistration,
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


class Visibility(TypedDict):
    location: str
    hidden: bool


class RegistrationReplay(LibraryRegistration):
    request: str


class PersonEdit(TypedDict, total=False):
    name: str
    note: str
    relationship: str
    removed: Literal[True]


@dataclass
class Registry:
    revision: str = ""
    assignments: dict[str, Assignment] = field(default_factory=dict)
    people: dict[str, PersonEdit] = field(default_factory=dict)
    visibility: dict[str, Visibility] = field(default_factory=dict)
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
    catalog: CatalogSnapshot | None = None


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


def _resolve_path(path: Path, *scopes: PathGuard) -> GenomeSelection:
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
    return genome_selection(scope, location["root"], location["path"], durable=True)


def _selection_file(file_id: str, chosen: GenomeSelection) -> LibraryFile:
    return LibraryFile(
        id=file_id,
        name=chosen.path.name,
        kind=chosen.kind,
        status="ready",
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
    def __init__(self, path: Path, *, mygenomes_root: Path | None = None) -> None:
        self.path = path
        self.mygenomes_root = mygenomes_root
        self.lock = threading.Lock()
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
            except (OSError, ValueError, RequestError):
                pass

    def close(self) -> None:
        self._sex.close()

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
        return Registry(
            revision=data["revision"],
            assignments=data["assignments"],
            people=data["people"],
            visibility=data["visibility"],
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
        payload = (
            _encoded(
                {
                    "revision": registry.revision,
                    "assignments": registry.assignments,
                    "people": registry.people,
                    "visibility": registry.visibility,
                    "registration": registration,
                }
            )
            + b"\n"
        )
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
        with self.lock:
            registry = self._read()
        resolved = self._resolve(scanned, registry, guard, browse_guard)
        library = self._combine(resolved, registry)
        if not include_unlisted:
            library["unlisted"] = []
        for person in library["people"]:
            if found := scanned.person_folders.get(person["id"]):
                owner, root = found
                person["folder"] = PurePath(
                    root.name, owner.relative_to(root)
                ).as_posix()
                if include_unlisted:
                    person["location"] = str(owner)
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
                if file["kind"] in {"BAM", "CRAM"} and file["id"] not in hidden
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
                path = resolved.locations[file["id"]]
                if selection := _assignment_selection(
                    path, resolved.stamps[file["id"]], browse_guard, roots
                ):
                    file["selection"] = selection
        for person in library["people"]:
            summarize_person_sex(person)
        exact_copies = relate_library(identities, results(identities.keys()))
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
        catalog = (
            overlay_mygenomes(
                self.mygenomes_root,
                scanned,
                registry,
                guard,
                names,
                files,
                stamps,
                locations,
            )
            if self.mygenomes_root is not None
            else None
        )
        aliases: dict[str, set[str]] = {}
        assigned: set[str] = set()
        migrated: dict[str, Assignment] = {}
        durable_browse = canonical_library_scope(browse_guard)
        for stored_id, assignment in registry.assignments.items():
            try:
                chosen = (
                    _resolve_path(Path(absolute), durable_browse)
                    if (absolute := assignment.get("location")) is not None
                    else genome_selection(
                        browse_guard, assignment["root"], assignment["path"]
                    )
                )
                file_id = _id(chosen.path)
                if file_id != stored_id and (
                    absolute is not None
                    or _id(chosen.root / assignment["path"]) != stored_id
                ):
                    continue
                aliases.setdefault(file_id, set()).add(stored_id)
                if chosen.fingerprint != assignment.get("fingerprint") or (
                    file_id != stored_id and file_id in assigned
                ):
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
                if absolute is None:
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
                chosen = _resolve_path(Path(entry["location"]), guard, durable_browse)
                if _id(chosen.path) != file_id:
                    continue
                files[file_id] = (_selection_file(file_id, chosen), None)
                stamps[file_id] = file_stamp(chosen.info)
                locations[file_id] = chosen.path
                visibility_only.add(file_id)
            except (OSError, RequestError):
                continue
        resolved = ResolvedScan(
            names,
            files,
            stamps,
            locations,
            aliases,
            visibility_only,
            scanned.truncated,
            catalog=catalog,
        )
        for file_id, assignment in migrated.items():
            self._set_assignment(registry, resolved, file_id, assignment)
            resolved.aliases.pop(file_id, None)
        return resolved

    def _inventory(
        self, registry: Registry, guard: PathGuard, browse_guard: PathGuard
    ) -> ResolvedScan:
        guard = canonical_library_scope(guard)
        return self._resolve(scan_library(guard), registry, guard, browse_guard)

    def _combine(self, scanned: ResolvedScan, registry: Registry) -> Library:
        people: dict[str, LibraryPerson] = {}
        unassigned: list[LibraryFile] = []
        unlisted: list[LibraryFile] = []

        catalog = scanned.catalog
        catalog_notes = catalog.notes if catalog else {}
        catalog_relationships = catalog.relationships if catalog else {}
        catalog_removed = catalog.removed if catalog else set()
        catalog_hidden = catalog.hidden if catalog else set()

        def ensure_person(pid: str, edit: PersonEdit) -> LibraryPerson:
            if pid not in people:
                person = LibraryPerson(
                    id=pid,
                    name=edit.get("name", scanned.names[pid]),
                    files=[],
                )
                if note := edit.get("note", catalog_notes.get(pid, "")):
                    person["note"] = note
                if relationship := edit.get(
                    "relationship", catalog_relationships.get(pid, "")
                ):
                    person["relationship"] = relationship
                people[pid] = person
            return people[pid]

        for file, person_id in scanned.files.values():
            hidden = registry.is_hidden(file["id"]) or file["id"] in catalog_hidden
            if hidden:
                unlisted.append(file)
            edit = registry.people.get(person_id, {}) if person_id is not None else {}
            removed = bool(edit.get("removed")) or (
                person_id is not None and person_id in catalog_removed
            )
            if person_id is None or removed:
                if not hidden:
                    unassigned.append(file)
                continue
            person = ensure_person(person_id, edit)
            if not hidden:
                person["files"].append(file)
        for person_id in catalog.active_people if catalog else ():
            if person_id in people or person_id in catalog_removed:
                continue
            edit = registry.people.get(person_id, {})
            if not edit.get("removed"):
                ensure_person(person_id, edit)
        for person in people.values():
            person["files"].sort(key=file_order)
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
            if self.mygenomes_root is not None and apply_mygenomes_edit(
                self.mygenomes_root, person_id, changes, registry, scanned, guard
            ):
                self._write(registry)
                return {"version": self._combine(scanned, registry)["version"]}
            if person_id not in registry.people and len(registry.people) >= MAX_RECORDS:
                raise _limit()
            registry.people.setdefault(person_id, {}).update(changes)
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
        with self.lock:
            registry = self._read()
            scanned = self._inventory(registry, guard, browse_guard)
            library = self._checked(version, scanned, registry)
            if listed:
                candidates = library["unlisted"]
            else:
                candidates = [
                    *library["unassigned"],
                    *(file for person in library["people"] for file in person["files"]),
                ]
            if not any(file["id"] == file_id for file in candidates):
                raise _not_found("file")
            if listed:
                if self.mygenomes_root is not None:
                    set_visibility_in_mygenomes(
                        self.mygenomes_root, scanned.locations[file_id], listed=True
                    )
                    if scanned.catalog is not None:
                        scanned.catalog.hidden.discard(file_id)
                if file_id in scanned.visibility_only:
                    # Remember an out-of-scan location without overriding a future grouping.
                    registry.visibility[file_id]["hidden"] = False
                elif file_id in registry.visibility:
                    del registry.visibility[file_id]
            else:
                persisted = (
                    self.mygenomes_root is not None
                    and set_visibility_in_mygenomes(
                        self.mygenomes_root, scanned.locations[file_id], listed=False
                    )
                )
                if persisted:
                    if scanned.catalog is not None:
                        scanned.catalog.hidden.add(file_id)
                    registry.visibility.pop(file_id, None)
                else:
                    if (
                        file_id not in registry.visibility
                        and len(registry.visibility) >= MAX_RECORDS
                    ):
                        raise _limit()
                    registry.visibility[file_id] = {
                        "location": str(scanned.locations[file_id]),
                        "hidden": True,
                    }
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
            if registry.is_hidden(file_id) or (
                scanned.catalog is not None and file_id in scanned.catalog.hidden
            ):
                raise RequestError(
                    409, "file_unlisted", "Restore this file before adding it."
                )
            existing_person: LibraryPerson | None = None
            if person_id:
                existing_person = next(
                    (
                        person
                        for person in library["people"]
                        if person["id"] == person_id
                    ),
                    None,
                )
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
            else:
                assert person_id is not None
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

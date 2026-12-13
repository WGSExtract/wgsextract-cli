"""Snapshot resolution, combination, and enrichment helpers for LibraryRegistry."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, TypedDict

from wgsextract_cli.core.dataless_io import without_dataless_materialization
from wgsextract_cli.core.paths import dataless_read_refused
from wgsextract_cli.core.person_photo import detect_person_photo
from wgsextract_cli.core.ref_library.remote_sizes import CACHE_FILE as REF_SIZES_FILE
from wgsextract_cli.core.ref_library.resolver import library_roots

from .catalog_sizes import catalog_sizes
from .library import LibraryScan, WatchedFiles, _id, file_order, file_stamp, watch_file
from .library_active import SourceStamp
from .library_browse import (
    GenomeSelection,
    canonical_library_scope,
    directory_genome_selections,
    genome_selection,
)
from .library_lineage import LibraryIdentity, LibraryResult, relate_library
from .library_metadata import (
    MyGenomesOverlay,
    apply_primary_marks,
    discover_source_overlays,
    effective_origin,
    is_protected_catalog_file,
    read_mygenomes_overlay_status,
)
from .library_mygenomes import CatalogSnapshot, overlay_mygenomes
from .library_readiness import add_readiness
from .library_sex import (
    LibrarySexScreen,
    LibrarySexSnapshot,
    SexCacheKey,
    summarize_person_sex,
)
from .library_variant_facts import VariantVerdicts
from .library_variant_sources import VariantHeader, relate_variant_sources
from .library_vcf_copies import relate_vcf_copies
from .operations import PathGuard, RequestError
from .transport import (
    CoverageSummary,
    Library,
    LibraryFile,
    LibraryPerson,
    LibrarySelection,
)

if TYPE_CHECKING:
    from .library_registry import Assignment, PersonEdit, Registry


class Location(TypedDict):
    root: str
    path: str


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
    source_overlays: dict[str, MyGenomesOverlay] = field(default_factory=dict)
    provenance_incomplete: bool = False
    provenance_online_only: bool = False
    catalog: CatalogSnapshot | None = None
    has_browse_only_external: bool = False
    dynamic_online_only: bool = False
    watched_files: set[Path] = field(default_factory=set)
    watched_dirs: set[Path] = field(default_factory=set)

    def all_overlays(self) -> tuple[MyGenomesOverlay, ...]:
        return (*self.overlays.values(), *self.source_overlays.values())


def encoded_json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def selection_file(file_id: str, chosen: GenomeSelection) -> LibraryFile:
    return LibraryFile(
        id=file_id,
        name=chosen.display_name or chosen.path.name,
        kind=chosen.kind,
        status="online_only" if chosen.online_only else "ready",
        size_bytes=chosen.info.st_size,
    )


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
        raise RequestError(404, "not_found", "This file is no longer available.")
    root, scope = candidates[0]
    location = _location(root, path)
    return genome_selection(
        scope,
        location["root"],
        location["path"],
        durable=True,
        allow_online_only=allow_online_only,
        use_cache=True,
    )


def _attach_assignment_selections(
    entries: Iterable[tuple[LibraryFile, Path, tuple[int, ...]]],
    scope: PathGuard,
    roots: list[tuple[Path, Path]],
    *,
    aliases: Mapping[str, tuple[str, str]] | None = None,
) -> None:
    pending: list[tuple[LibraryFile, Path, tuple[int, ...]]] = []
    for entry in entries:
        file, path, stamp = entry
        alias = aliases.get(file["id"]) if aliases is not None else None
        if alias is not None:
            alias_root, alias_path = alias
            try:
                alias_chosen = genome_selection(scope, alias_root, alias_path)
            except RequestError as error:
                if error.code == "file_online_only":
                    file["status"] = "online_only"
                    continue
            else:
                if alias_chosen.path == path and file_stamp(alias_chosen.info) == stamp:
                    file["selection"] = LibrarySelection(
                        root=alias_root,
                        path=alias_path,
                        file_version=alias_chosen.file_version,
                    )
                    continue
        pending.append(entry)
    for root, actual in roots:
        if not pending:
            return
        root_id = _id(root)
        by_parent: dict[
            str, list[tuple[LibraryFile, Path, tuple[int, ...], str, str]]
        ] = {}
        remaining: list[tuple[LibraryFile, Path, tuple[int, ...]]] = []
        for entry in pending:
            file, path, stamp = entry
            if not path.is_relative_to(actual):
                remaining.append(entry)
                continue
            relative = path.relative_to(actual).as_posix()
            parent_rel, _, name = relative.rpartition("/")
            by_parent.setdefault(parent_rel, []).append(
                (file, path, stamp, relative, name)
            )
        for parent_rel, group in by_parent.items():
            selections = directory_genome_selections(
                scope, root_id, parent_rel, (item[4] for item in group)
            )
            for file, path, stamp, relative, name in group:
                chosen = selections.get(name)
                if chosen == "online_only":
                    file["status"] = "online_only"
                    continue
                if (
                    isinstance(chosen, GenomeSelection)
                    and chosen.path == path
                    and file_stamp(chosen.info) == stamp
                ):
                    file["selection"] = LibrarySelection(
                        root=root_id, path=relative, file_version=chosen.file_version
                    )
                else:
                    remaining.append((file, path, stamp))
        pending = remaining


def _attach_person_folders(
    people: list[LibraryPerson],
    scanned: LibraryScan,
    guard: PathGuard,
    *,
    include_unlisted: bool,
    watched_files: WatchedFiles | None = None,
) -> None:
    on_candidate = (
        (lambda candidate: watch_file(watched_files, candidate))
        if watched_files is not None
        else None
    )
    for person in people:
        if found := scanned.person_folders.get(person["id"]):
            owner, root = found
            person["folder"] = PurePath(root.name, owner.relative_to(root)).as_posix()
            if include_unlisted:
                person["location"] = str(owner)
            if photo := detect_person_photo(
                owner,
                person_name=person["name"],
                allowed=guard.allows,
                on_candidate=on_candidate,
            ):
                person["avatar"] = photo.to_wire()
                watch_file(watched_files, photo.path)


@without_dataless_materialization()
def resolve_scan(
    scanned: LibraryScan,
    registry: Registry,
    guard: PathGuard,
    browse_guard: PathGuard,
    *,
    set_assignment: Callable[[Registry, ResolvedScan, str, Assignment], None],
    mygenomes_root: Path | None = None,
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
            mygenomes_root,
            scanned,
            registry,
            guard,
            names,
            files,
            stamps,
            locations,
        )
        if mygenomes_root is not None
        else None
    )
    aliases: dict[str, set[str]] = {}
    assigned: set[str] = set()
    migrated: dict[str, Assignment] = {}
    has_browse_only_external = False
    durable_browse = canonical_library_scope(browse_guard)
    for stored_id, assignment in registry.assignments.items():
        try:
            absolute = assignment.get("location")
            alias_root = assignment.get("root")
            alias_path = assignment.get("path")
            if (
                absolute is not None
                and alias_root is not None
                and alias_path is not None
            ):
                chosen = genome_selection(
                    browse_guard,
                    alias_root,
                    alias_path,
                    durable=True,
                    allow_online_only=True,
                )
                if str(chosen.path) != absolute:
                    continue
            elif absolute is not None:
                chosen = _resolve_path(
                    Path(absolute), durable_browse, allow_online_only=True
                )
            else:
                chosen = genome_selection(
                    browse_guard,
                    assignment["root"],
                    assignment["path"],
                    allow_online_only=True,
                    use_cache=True,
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
            if not guard.allows_in_roots(chosen.path) or (
                alias_root is not None and alias_path is not None
            ):
                has_browse_only_external = True
            stamp = file_stamp(chosen.info)
            previous = files.get(file_id)
            file = (
                previous[0]
                if previous
                and stamps[file_id] == stamp
                and (not chosen.online_only or previous[0]["status"] == "online_only")
                else selection_file(file_id, chosen)
            )
            person_id = assignment["person"]
            names.setdefault(person_id, assignment["name"])
            files[file_id] = (file, person_id)
            stamps[file_id] = stamp
            locations[file_id] = chosen.path
            assigned.add(file_id)
            if absolute is None and not chosen.online_only:
                migrated_entry: Assignment = {
                    "person": person_id,
                    "name": assignment["name"],
                    "fingerprint": chosen.fingerprint,
                    "location": str(chosen.path),
                }
                if chosen.root.joinpath(*assignment["path"].split("/")) != chosen.path:
                    migrated_entry["root"] = assignment["root"]
                    migrated_entry["path"] = assignment["path"]
                migrated[file_id] = migrated_entry
            else:
                migrated.pop(file_id, None)
        except (OSError, RequestError):
            # A missing/unresolvable browse-only assignment could reappear on disk;
            # skip snapshot caching if an assignment sits outside scan roots.
            raw_location = assignment.get("location")
            if (
                raw_location is None
                or not guard.allows_in_roots(raw_location)
                or ("root" in assignment and "path" in assignment)
            ):
                has_browse_only_external = True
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
            if not guard.allows_in_roots(chosen.path):
                has_browse_only_external = True
            files[file_id] = (selection_file(file_id, chosen), None)
            stamps[file_id] = file_stamp(chosen.info)
            locations[file_id] = chosen.path
            visibility_only.add(file_id)
        except (OSError, RequestError):
            if not guard.allows_in_roots(entry["location"]):
                has_browse_only_external = True
            continue
    person_folders = {
        pid: folder for pid, (folder, _root) in scanned.person_folders.items()
    }
    overlays: dict[str, MyGenomesOverlay] = {}
    person_catalog_unreadable = False
    person_catalog_online_only = False
    for pid, folder in person_folders.items():
        res = read_mygenomes_overlay_status(folder, guard)
        if res.unreadable:
            person_catalog_unreadable = True
            if res.online_only:
                person_catalog_online_only = True
        elif res.overlay is not None:
            overlays[pid] = res.overlay
    source_discovery = discover_source_overlays(
        locations.values(), person_folders.values(), guard, browse_guard
    )
    watched_files: set[Path] = set(source_discovery.watched_files)
    if catalog is not None:
        watched_files.update(catalog.checked_files)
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
        source_overlays=source_discovery.overlays,
        provenance_incomplete=(
            person_catalog_unreadable
            or source_discovery.incomplete
            or bool(catalog and catalog.unreadable)
        ),
        provenance_online_only=(
            person_catalog_online_only or source_discovery.online_only
        ),
        catalog=catalog,
        has_browse_only_external=has_browse_only_external,
        dynamic_online_only=bool(catalog and catalog.dynamic_online_only),
        watched_files=watched_files,
        watched_dirs=set(source_discovery.watched_dirs),
    )
    for file_id, assignment in migrated.items():
        set_assignment(registry, resolved, file_id, assignment)
        resolved.aliases.pop(file_id, None)
    return resolved


def combine_library(
    registry_path: Path, scanned: ResolvedScan, registry: Registry
) -> Library:
    people: dict[str, LibraryPerson] = {}
    unassigned: list[LibraryFile] = []
    unlisted: list[LibraryFile] = []
    all_overlays = scanned.all_overlays()
    catalog = scanned.catalog
    catalog_notes = catalog.notes if catalog else {}
    catalog_relationships = catalog.relationships if catalog else {}
    catalog_removed = catalog.removed if catalog else set()
    catalog_hidden = catalog.hidden if catalog else set()

    def ensure_person(person_id: str, edit: PersonEdit) -> LibraryPerson:
        if person_id not in people:
            overlay = scanned.overlays.get(person_id)
            person = LibraryPerson(
                id=person_id,
                name=edit.get("name", scanned.names[person_id]),
                files=[],
            )
            if note := edit.get("note", catalog_notes.get(person_id, "")):
                person["note"] = note
            if relationship := edit.get(
                "relationship", catalog_relationships.get(person_id, "")
            ):
                person["relationship"] = relationship
            first_tested = (
                edit["first_tested"]
                if "first_tested" in edit
                else (overlay.first_tested if overlay else "")
            )
            if first_tested:
                person["first_tested"] = first_tested
            if catalog is not None and person_id in catalog.unreadable:
                person["catalog_unreadable"] = True
            people[person_id] = person
        return people[person_id]

    for file, person_id in scanned.files.values():
        file["origin"] = effective_origin(
            file["id"],
            scanned.locations[file["id"]],
            registry.origins,
            all_overlays,
        )
        file.pop("primary", None)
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
        if not registry.people.get(person_id, {}).get("removed"):
            ensure_person(person_id, registry.people.get(person_id, {}))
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
        if created_first_tested := edit.get("first_tested"):
            person["first_tested"] = created_first_tested
        people[person_id] = person
    for person_id, person in people.items():
        person["files"].sort(key=file_order)
        apply_primary_marks(person, person_id, scanned, registry)
    # Cover both registry edits and an inventory change under the same opaque token.
    library = Library(
        people=sorted(people.values(), key=lambda p: (p["name"].casefold(), p["id"])),
        unassigned=sorted(unassigned, key=file_order),
        unlisted=sorted(unlisted, key=file_order),
        truncated=scanned.truncated,
        version="",
    )
    library["version"] = hashlib.sha256(
        encoded_json([_id(registry_path), registry.revision, library, scanned.stamps])
    ).hexdigest()
    return library


@without_dataless_materialization()
def enrich_static_snapshot(
    library: Library,
    scanned: LibraryScan,
    resolved: ResolvedScan,
    guard: PathGuard,
    browse_guard: PathGuard,
    *,
    include_unlisted: bool,
    variant_verdicts: VariantVerdicts,
    sex: LibrarySexScreen,
    assignments: Mapping[str, Assignment] | None = None,
    watched_files: WatchedFiles | None = None,
    sex_keys: set[SexCacheKey] | None = None,
    evicted_ids: Collection[str] = (),
) -> tuple[Library, dict[LibraryIdentity, str]]:
    """Run filesystem/readiness/sex/selection enrichment independent of live jobs."""
    if not include_unlisted:
        library["unlisted"] = []
    _attach_person_folders(
        library["people"],
        scanned,
        guard,
        include_unlisted=include_unlisted,
        watched_files=watched_files,
    )
    identity_ids: dict[LibraryIdentity, str] = {}
    variant_headers: dict[str, VariantHeader] = {}
    browse_scope = canonical_library_scope(browse_guard)
    ref_root = library_roots(None).root
    if watched_files is not None and ref_root:
        sizes_cache = Path(ref_root) / REF_SIZES_FILE
        if guard.allows(sizes_cache):
            watch_file(watched_files, sizes_cache)
    sizes = catalog_sizes(ref_root, guard)
    hidden = {file["id"] for file in library["unlisted"]}
    evicted_set = frozenset(evicted_ids)
    sex_snapshot = LibrarySexSnapshot()
    for file in (
        *library["unlisted"],
        *library["unassigned"],
        *(file for person in library["people"] for file in person["files"]),
    ):
        path = resolved.locations[file["id"]]
        stamp = resolved.stamps[file["id"]]
        if identity := LibraryIdentity.from_stamp(path, stamp):
            identity_ids[identity] = file["id"]
        if include_unlisted:
            file["location"] = str(path)
        listed = file["id"] not in hidden
        if include_unlisted and listed:
            file["generation"] = hashlib.sha256(
                encoded_json([file["id"], stamp])
            ).hexdigest()
        if file["id"] in evicted_set:
            file["status"] = "online_only"
        if file["status"] == "online_only":
            continue
        if not listed and file["kind"] in {"VCF", "gVCF"}:
            continue
        variant = add_readiness(
            file,
            path,
            stamp,
            guard,
            browse_scope,
            variant_verdicts=variant_verdicts,
            ref_root=ref_root,
            sizes=sizes,
            watched_files=watched_files,
        )
        if listed:
            try:
                sex.add(
                    file,
                    path,
                    stamp,
                    guard,
                    browse_scope,
                    snapshot=sex_snapshot,
                    scanned_workspace=scanned.workspaces.get(file["id"]),
                )
            except OSError as error:
                if not dataless_read_refused(error):
                    raise
                file["status"] = "online_only"
        if file.get("status") == "online_only":
            continue
        if variant and include_unlisted:
            variant_headers[file["id"]] = variant
    sex.finish(sex_snapshot)
    if watched_files is not None:
        for watched_path, watched_stamp in sex_snapshot.watched_files.items():
            watched_files.setdefault(watched_path, watched_stamp)
    if sex_keys is not None:
        sex_keys.update(sex_snapshot.used_keys)
    if include_unlisted:
        relate_variant_sources(library["people"], variant_headers)
        roots = sorted(
            zip(browse_guard.roots, browse_scope.roots, strict=False),
            key=lambda pair: -len(pair[1].parts),
        )
        file_aliases = (
            {
                file_id: (recorded["root"], recorded["path"])
                for file_id, recorded in assignments.items()
                if "root" in recorded and "path" in recorded
            }
            if assignments
            else None
        )
        _attach_assignment_selections(
            (
                (file, resolved.locations[file["id"]], resolved.stamps[file["id"]])
                for file in (
                    *library["unassigned"],
                    *(file for person in library["people"] for file in person["files"]),
                )
                if file["status"] != "online_only"
            ),
            browse_guard,
            roots,
            aliases=file_aliases,
        )
    for person in library["people"]:
        summarize_person_sex(person)
    return library, identity_ids


@without_dataless_materialization()
def apply_job_enrichment(
    library: Library,
    identity_ids: Mapping[LibraryIdentity, str],
    locations: dict[str, Path],
    stamps: dict[str, tuple[int, ...]],
    registry_origins: Mapping[str, str],
    all_overlays: tuple[MyGenomesOverlay, ...],
    *,
    include_unlisted: bool,
    results: Callable[[Collection[LibraryIdentity]], Iterable[LibraryResult]],
    coverage: Callable[
        [Collection[LibraryIdentity]], Mapping[LibraryIdentity, CoverageSummary]
    ]
    | None = None,
    active_sources: Mapping[SourceStamp, str] | None = None,
) -> Library:
    """Apply live job relations, coverage receipts, and active job markers."""
    hidden = {file["id"] for file in library["unlisted"]}
    files_by_id: dict[str, LibraryFile] = {}
    for file in (
        *library["unlisted"],
        *library["unassigned"],
        *(file for person in library["people"] for file in person["files"]),
    ):
        files_by_id[file["id"]] = file
        if (
            include_unlisted
            and active_sources
            and file.get("status") != "online_only"
            and (job := active_sources.get((locations[file["id"]], stamps[file["id"]])))
        ):
            file["active_job"] = job
    identities: dict[LibraryIdentity, LibraryFile] = {
        identity: files_by_id[file_id]
        for identity, file_id in identity_ids.items()
        if file_id in files_by_id
    }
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
    exact_copies = relate_library(identities, results(identities.keys()))
    for person in library["people"]:
        for file in person["files"]:
            if (
                file.get("job")
                and file["id"] not in registry_origins
                and not is_protected_catalog_file(locations[file["id"]], all_overlays)
            ):
                file["origin"] = "generated"
    for group in (
        library["unassigned"],
        *(person["files"] for person in library["people"]),
    ):
        relate_vcf_copies(group, locations, stamps, exact_copies)
    return library


@without_dataless_materialization()
def enrich_snapshot(
    library: Library,
    scanned: LibraryScan,
    resolved: ResolvedScan,
    registry: Registry,
    guard: PathGuard,
    browse_guard: PathGuard,
    *,
    include_unlisted: bool,
    variant_verdicts: VariantVerdicts,
    sex: LibrarySexScreen,
    results: Callable[[Collection[LibraryIdentity]], Iterable[LibraryResult]],
    coverage: Callable[
        [Collection[LibraryIdentity]], Mapping[LibraryIdentity, CoverageSummary]
    ]
    | None = None,
    active_sources: Mapping[SourceStamp, str] | None = None,
) -> Library:
    library, identity_ids = enrich_static_snapshot(
        library,
        scanned,
        resolved,
        guard,
        browse_guard,
        include_unlisted=include_unlisted,
        variant_verdicts=variant_verdicts,
        sex=sex,
        assignments=registry.assignments,
    )
    return apply_job_enrichment(
        library,
        identity_ids,
        resolved.locations,
        resolved.stamps,
        registry.origins,
        resolved.all_overlays(),
        include_unlisted=include_unlisted,
        results=results,
        coverage=coverage,
        active_sources=active_sources,
    )

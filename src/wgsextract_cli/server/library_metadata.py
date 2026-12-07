"""Registry metadata mutation helpers and MyGenomes synchronization facade."""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypedDict

from wgsextract_cli.core.genome_library import GENOME_CONFIG_KEYS
from wgsextract_cli.core.mygenomes.catalog import path_key
from wgsextract_cli.core.mygenomes.files import Origin
from wgsextract_cli.core.mygenomes.plan import primary_slot

from .library_browse import canonical_library_scope
from .library_catalog_io import PreparedCatalogSave, save_catalog
from .library_catalog_sync import (
    _FASTQ_PRIMARY_SLOTS,
    MyGenomesOverlay,
    OverlayReadResult,
    PrimaryUpdate,
    RemovedCatalogRecord,
    SourceOverlayDiscovery,
    _are_fastq_mates,
    _fastq_mate_slot,
    _load_mygenomes_entry,
    _save_mygenomes_entry,
    capture_mygenomes_removal,
    discover_source_overlays,
    effective_origin,
    explicit_catalog_origin,
    is_protected_catalog_file,
    prepare_mygenomes_origins,
    prepare_mygenomes_person,
    prepare_mygenomes_primary,
    prepare_mygenomes_remove_files,
    prepare_mygenomes_restore_files,
    prepare_mygenomes_unlist,
    read_existing_mygenomes_overlay,
    read_existing_mygenomes_overlay_status,
    read_mygenomes_overlay,
    read_mygenomes_overlay_status,
    sync_mygenomes_origins,
    sync_mygenomes_person,
    sync_mygenomes_primary,
    sync_mygenomes_remove_files,
    sync_mygenomes_restore_files,
)
from .library_lineage import LibraryIdentity, LibraryResult
from .library_mygenomes_writes import sync_catalog_visibility
from .library_outputs import (
    SidecarStamp,
    VerifiedFile,
    _dir_inside_scope,
    delete_verified_outputs,
    destructive_removal_blocker,
    removable_outputs_list,
    removable_outputs_plan,
    removable_outputs_version,
    unlink_verified_file,
    verified_indexes,
    verify_regular_file_in_root,
)
from .operations import PathGuard, RequestError
from .transport import GenomeKind, Library, LibraryFile, LibraryPerson

if TYPE_CHECKING:
    from .library_registry import PersonEdit, Registry, ResolvedScan, Visibility

_KIND_TO_ROLE: dict[str, str] = {
    "BAM": "alignment",
    "CRAM": "alignment",
    "VCF": "vcf",
    "gVCF": "vcf",
    "FASTQ": "fastq",
    "RAW": "microarray",
}


class RemovedPrimaryRecordRequired(TypedDict):
    """Required fields for registry primary slots held before unlisting."""

    person_id: str
    slots: list[str]


class RemovedPrimaryRecord(RemovedPrimaryRecordRequired, total=False):
    """Registry primary slots held by a file before it was unlisted."""

    mate: dict[str, str]


def file_primary_slot(kind: GenomeKind, path: Path) -> str | None:
    """Map a server ``LibraryFile`` kind and path to a MyGenomes primary slot."""
    role = _KIND_TO_ROLE.get(kind, "other")
    return primary_slot(role, path)


def refresh_mygenomes_overlays(
    scanned: ResolvedScan,
    person_ids: Iterable[str],
    guard: PathGuard,
    *,
    folders: Iterable[Path] = (),
) -> None:
    """Reload affected overlays after TOML sync, retaining checked file stamps."""
    folder_list = list(folders)
    target_keys = {path_key(folder) for folder in folder_list}
    pids = set(person_ids)
    for pid, folder in scanned.person_folders.items():
        if path_key(folder) in target_keys:
            pids.add(pid)
    for pid in pids:
        person_folder = scanned.person_folders.get(pid)
        if person_folder is None:
            continue
        res = read_mygenomes_overlay_status(person_folder, guard)
        if res.unreadable:
            scanned.overlays.pop(pid, None)
            scanned.provenance_incomplete = True
            if res.online_only:
                scanned.provenance_online_only = True
        elif res.overlay is None:
            scanned.overlays.pop(pid, None)
        else:
            scanned.overlays[pid] = res.overlay
    for folder in folder_list:
        key = path_key(folder)
        if key in scanned.source_overlays:
            res = read_existing_mygenomes_overlay_status(folder, guard)
            if res.unreadable:
                scanned.source_overlays.pop(key, None)
                scanned.provenance_incomplete = True
                if res.online_only:
                    scanned.provenance_online_only = True
            elif res.overlay is None:
                scanned.source_overlays.pop(key, None)
            else:
                scanned.source_overlays[key] = res.overlay


def clear_synced_person_override(
    registry: Registry,
    person_id: str,
    field: Literal["first_tested", "primary"],
) -> None:
    """Drop a persisted registry override once ``genome-config.toml`` holds it."""
    edit = registry.people.get(person_id)
    if edit is None:
        return
    edit.pop(field, None)
    if not edit:
        registry.people.pop(person_id, None)


def apply_primary_marks(
    person: LibraryPerson,
    person_id: str,
    scanned: ResolvedScan,
    registry: Registry,
) -> None:
    """Mark each person's effective primary files across alignment/vcf/fastq slots."""
    by_id = {file["id"]: file for file in person["files"]}
    by_path = {
        path_key(scanned.locations[file["id"]]): file["id"] for file in person["files"]
    }
    chosen: dict[str, str] = {}
    if overlay := scanned.overlays.get(person_id):
        for slot, target_key in overlay.primary_by_path.items():
            if fid := by_path.get(target_key):
                chosen[slot] = fid
    edit = registry.people.get(person_id, {})
    for slot, fid in edit.get("primary", {}).items():
        if not fid:
            chosen.pop(slot, None)
        elif fid in by_id:
            chosen[slot] = fid
    for fid in chosen.values():
        by_id[fid]["primary"] = True


def apply_job_origins(
    person: LibraryPerson,
    scanned: ResolvedScan,
    registry: Registry,
    results: Callable[[Collection[LibraryIdentity]], Iterable[LibraryResult]] | None,
) -> None:
    """Promote job-produced outputs to ``generated`` unless explicitly marked ``lab``."""
    if results is None:
        return
    identities: dict[LibraryIdentity, LibraryFile] = {}
    for file in person["files"]:
        fid = file["id"]
        if ident := LibraryIdentity.from_stamp(
            scanned.locations[fid], scanned.stamps[fid]
        ):
            identities[ident] = file
    if not identities:
        return
    all_overlays = scanned.all_overlays()
    for result in results(identities.keys()):
        matched = identities.get(result.output)
        if matched is None or matched["id"] in registry.origins:
            continue
        if is_protected_catalog_file(scanned.locations[matched["id"]], all_overlays):
            continue
        matched["origin"] = "generated"


def mutate_primary(
    person_id: str,
    file_id: str,
    library: Library,
    scanned: ResolvedScan,
    registry: Registry,
    max_records: int,
    *,
    mate_file_id: str | None = None,
) -> PrimaryUpdate:
    """Validate and store a primary-file update on ``registry``; return target paths."""
    person = next((item for item in library["people"] if item["id"] == person_id), None)
    if person is None:
        raise RequestError(404, "not_found", "This person is no longer available.")
    file = next((item for item in person["files"] if item["id"] == file_id), None)
    if file is None:
        raise RequestError(404, "not_found", "This file is no longer available.")
    path = scanned.locations[file_id]
    slot = file_primary_slot(file["kind"], path)
    if slot is None:
        raise RequestError(
            400,
            "usage",
            f"{file['name']} cannot be set as a default alignment, VCF, or FASTQ.",
        )
    mate_path: Path | None = None
    mate_slot: str | None = None
    if mate_file_id is not None:
        if mate_file_id == file_id:
            raise RequestError(
                400, "usage", "Paired default FASTQ files must be two distinct files."
            )
        mate_file = next(
            (item for item in person["files"] if item["id"] == mate_file_id), None
        )
        if mate_file is None:
            raise RequestError(404, "not_found", "This file is no longer available.")
        mate_path = scanned.locations[mate_file_id]
        mate_slot = file_primary_slot(mate_file["kind"], mate_path)
        if {slot, mate_slot} != {"fastq_r1", "fastq_r2"}:
            raise RequestError(
                400,
                "usage",
                "Paired default files must be read 1 and read 2 FASTQ mates.",
            )
        r1_path, r2_path = (
            (path, mate_path) if slot == "fastq_r1" else (mate_path, path)
        )
        if not _are_fastq_mates(r1_path, r2_path):
            raise RequestError(
                400,
                "usage",
                "Paired default files must be matching read 1 and read 2 FASTQ mates.",
            )
    elif slot == "fastq_r2":
        r1_mates = [
            (candidate["id"], scanned.locations[candidate["id"]])
            for candidate in person["files"]
            if candidate["id"] != file_id
            and file_primary_slot(candidate["kind"], scanned.locations[candidate["id"]])
            == "fastq_r1"
            and _are_fastq_mates(scanned.locations[candidate["id"]], path)
        ]
        if len(r1_mates) != 1:
            raise RequestError(
                400,
                "usage",
                f"{file['name']} cannot be set as the default FASTQ without an active read 1 mate.",
            )
        mate_file_id, mate_path = r1_mates[0]
        mate_slot = "fastq_r1"
    if person_id not in registry.people and len(registry.people) >= max_records:
        raise RequestError(409, "conflict", "This library has reached its edit limit.")
    person_edit = registry.people.setdefault(person_id, {})
    primary = dict(person_edit.get("primary", {}))
    primary[slot] = file_id
    clear_fastq_r2 = False
    if mate_file_id is not None and mate_slot is not None:
        primary[mate_slot] = mate_file_id
    elif slot == "fastq_r1":
        primary["fastq_r2"] = ""
        clear_fastq_r2 = True
    person_edit["primary"] = primary
    return PrimaryUpdate(
        path=path,
        mate_path=mate_path,
        clear_fastq_r2=clear_fastq_r2,
        file_id=file_id,
        mate_file_id=mate_file_id,
    )


def _person_label(
    person_id: str | None,
    person_names: dict[str, str],
    scanned: ResolvedScan,
    registry: Registry,
) -> str:
    if person_id is None:
        return "Unassigned"
    if name := person_names.get(person_id):
        return name
    if edit := registry.people.get(person_id):
        if edit_name := edit.get("name"):
            return edit_name
    return scanned.names.get(person_id, person_id)


def _group_file_ids_by_person(
    file_ids: list[str],
    owners: dict[str, str | None],
    person_names: dict[str, str],
    scanned: ResolvedScan,
    registry: Registry,
) -> list[tuple[str | None, str, list[str]]]:
    groups: list[tuple[str | None, str, list[str]]] = []
    index_by_owner: dict[str | None, int] = {}
    for fid in file_ids:
        pid = owners[fid]
        idx = index_by_owner.get(pid)
        if idx is None:
            index_by_owner[pid] = len(groups)
            label = _person_label(pid, person_names, scanned, registry)
            groups.append((pid, label, [fid]))
        else:
            groups[idx][2].append(fid)
    return groups


def _batch_failure_error(
    error: Exception,
    applied: list[str],
    unapplied: list[str],
    *,
    multi_person: bool,
) -> RequestError:
    status = error.status if isinstance(error, RequestError) else 500
    code = error.code if isinstance(error, RequestError) else "registry_save_failed"
    if not multi_person:
        if isinstance(error, RequestError):
            return error
        return RequestError(status, code, f"Could not save library state: {error}")
    applied_str = ", ".join(applied) if applied else "none"
    unapplied_str = ", ".join(unapplied)
    return RequestError(
        status,
        code,
        f"{error} Applied: {applied_str}. Not applied: {unapplied_str}.",
    )


def _is_active_registry_file(
    fid: str,
    pid: str,
    scanned: ResolvedScan,
    registry: Registry,
    restoring: set[str],
) -> bool:
    found = scanned.files.get(fid)
    if found is None or found[1] != pid:
        return False
    return fid in restoring or not registry.is_hidden(fid)


def _restore_registry_primary_slots(
    fid: str,
    saved_primary: RemovedPrimaryRecord,
    scanned: ResolvedScan,
    registry: Registry,
    max_records: int,
    restoring: set[str],
) -> None:
    p_pid = saved_primary.get("person_id")
    p_slots = saved_primary.get("slots")
    if not isinstance(p_pid, str) or not isinstance(p_slots, list):
        return
    valid_slots = [
        slot for slot in p_slots if isinstance(slot, str) and slot in GENOME_CONFIG_KEYS
    ]
    if not valid_slots:
        return
    if p_pid not in registry.people and len(registry.people) >= max_records:
        return
    raw_mate = saved_primary.get("mate")
    mate_map: dict[str, str] = (
        {
            k: v
            for k, v in raw_mate.items()
            if isinstance(k, str)
            and k in _FASTQ_PRIMARY_SLOTS
            and isinstance(v, str)
            and v
        }
        if isinstance(raw_mate, dict)
        else {}
    )
    person_edit = registry.people.setdefault(p_pid, {})
    primary = dict(person_edit.get("primary", {}))
    changed = False
    for slot in valid_slots:
        mate_slot = _fastq_mate_slot(slot)
        if mate_slot is None:
            if primary.get(slot):
                continue
            primary[slot] = fid
            changed = True
            continue
        mate_fid = mate_map.get(mate_slot)
        cur_self = primary.get(slot)
        cur_mate = primary.get(mate_slot)
        if cur_self and cur_self != fid:
            continue
        if cur_mate and cur_mate != mate_fid:
            continue
        primary[slot] = fid
        changed = True
        if mate_fid is not None and _is_active_registry_file(
            mate_fid, p_pid, scanned, registry, restoring
        ):
            primary[mate_slot] = mate_fid
        elif cur_mate:
            f_path = scanned.locations.get(fid)
            m_path = scanned.locations.get(cur_mate)
            if f_path is None or m_path is None:
                primary.pop(mate_slot, None)
            else:
                r1, r2 = (f_path, m_path) if slot == "fastq_r1" else (m_path, f_path)
                if not _are_fastq_mates(r1, r2):
                    primary.pop(mate_slot, None)
        elif mate_slot in primary:
            primary.pop(mate_slot, None)
    if changed:
        person_edit["primary"] = primary
    elif not person_edit:
        registry.people.pop(p_pid, None)


def _catalog_folders_for_path(
    path: Path,
    owner_id: str | None,
    scanned: ResolvedScan,
) -> list[Path]:
    key = path_key(path)
    by_key: dict[str, Path] = {}
    if (
        owner_id is not None
        and (folder := scanned.person_folders.get(owner_id))
        and path.is_relative_to(folder)
    ):
        by_key[path_key(folder)] = folder
    for overlay in scanned.all_overlays():
        if key in overlay.origin_by_path or (
            # A file its folder's entry excludes now belongs to another catalog.
            path.is_relative_to(overlay.folder) and key not in overlay.excluded_keys
        ):
            by_key[path_key(overlay.folder)] = overlay.folder
    return list(by_key.values())


def prepare_origin_updates(
    file_ids: list[str],
    origin: Origin,
    scanned: ResolvedScan,
    guard: PathGuard,
) -> tuple[list[PreparedCatalogSave], list[Path]]:
    """Prepare MyGenomes origin updates across owner and source catalogs."""
    owner_by_fid: dict[str, str | None] = {
        fid: scanned.files[fid][1] for fid in file_ids if fid in scanned.files
    }
    overlay_keys = {path_key(ov.folder) for ov in scanned.all_overlays()}
    by_folder: dict[str, tuple[Path, dict[str, tuple[Path, Origin]]]] = {}
    for fid in file_ids:
        path = scanned.locations[fid]
        for folder in _catalog_folders_for_path(path, owner_by_fid.get(fid), scanned):
            bucket = by_folder.setdefault(path_key(folder), (folder, {}))[1]
            bucket[path_key(path)] = (path, origin)
    scope = canonical_library_scope(guard)
    prepared: list[PreparedCatalogSave] = []
    affected_folders: list[Path] = []
    for folder_key, (folder, updates_map) in by_folder.items():
        affected_folders.append(folder)
        if item := prepare_mygenomes_origins(folder, guard, list(updates_map.values())):
            prepared.append(item)
        elif folder_key in overlay_keys:
            if not _dir_inside_scope(folder, scope):
                raise RequestError(
                    403,
                    "path_not_allowed",
                    f"Cannot change file origin because source catalog {folder} "
                    "is outside allowed writable folders.",
                )
            raise RequestError(
                409,
                "conflict",
                f"Cannot update authoritative genome-config.toml in {folder}.",
            )
    return prepared, affected_folders


def commit_person_edit(
    person_id: str,
    changes: PersonEdit,
    scanned: ResolvedScan,
    registry: Registry,
    guard: PathGuard,
    write_registry: Callable[[], None],
) -> None:
    """Commit person metadata edits across ``genome-config.toml`` and ``library.json``."""
    prepared = (
        prepare_mygenomes_person(
            scanned.person_folders.get(person_id),
            guard,
            name=changes.get("name"),
            first_tested=changes.get("first_tested"),
        )
        if ("name" in changes or "first_tested" in changes)
        else None
    )
    if prepared is not None:
        save_catalog(prepared)
        refresh_mygenomes_overlays(scanned, [person_id], guard)
        if "first_tested" in changes and person_id in scanned.overlays:
            clear_synced_person_override(registry, person_id, "first_tested")
    write_registry()


def commit_primary_update(
    person_id: str,
    update: PrimaryUpdate,
    scanned: ResolvedScan,
    registry: Registry,
    guard: PathGuard,
    write_registry: Callable[[], None],
) -> None:
    """Commit primary-file changes across ``genome-config.toml`` and ``library.json``."""
    all_overlays = scanned.all_overlays()
    origins: dict[str, Origin] = {}
    targets: list[tuple[str | None, Path]] = [(update.file_id, update.path)]
    if update.mate_path is not None:
        targets.append((update.mate_file_id, update.mate_path))
    id_by_path: dict[str, str] | None = None
    for fid, path in targets:
        key = path_key(path)
        if fid is None:
            if id_by_path is None:
                id_by_path = {
                    path_key(loc): item_id for item_id, loc in scanned.locations.items()
                }
            fid = id_by_path.get(key, "")
        origins[key] = effective_origin(fid, path, registry.origins, all_overlays)
    prepared = prepare_mygenomes_primary(
        scanned.person_folders.get(person_id),
        guard,
        update,
        origins=origins,
    )
    if prepared is not None:
        save_catalog(prepared)
        refresh_mygenomes_overlays(scanned, [person_id], guard)
        if person_id in scanned.overlays:
            clear_synced_person_override(registry, person_id, "primary")
    write_registry()


def apply_origin_batch(
    file_ids: list[str],
    origin: Origin,
    library: Library,
    scanned: ResolvedScan,
    registry: Registry,
    max_records: int,
    guard: PathGuard,
    write_registry: Callable[[], None],
) -> None:
    """Validate and apply lab/generated origin toggles one person at a time."""
    owners: dict[str, str | None] = {
        file["id"]: scanned.files[file["id"]][1] for file in library["unassigned"]
    }
    person_names: dict[str, str] = {}
    for person in library["people"]:
        person_names[person["id"]] = person["name"]
        for file in person["files"]:
            owners[file["id"]] = person["id"]
    if any(fid not in owners for fid in file_ids):
        raise RequestError(404, "not_found", "This file is no longer available.")
    new_keys = sum(fid not in registry.origins for fid in file_ids)
    if len(registry.origins) + new_keys > max_records:
        raise RequestError(409, "conflict", "This library has reached its edit limit.")

    scope = canonical_library_scope(guard)
    overlay_keys = {path_key(ov.folder) for ov in scanned.all_overlays()}
    for fid in file_ids:
        path = scanned.locations[fid]
        for folder in _catalog_folders_for_path(path, owners[fid], scanned):
            if path_key(folder) in overlay_keys and not _dir_inside_scope(
                folder, scope
            ):
                raise RequestError(
                    403,
                    "path_not_allowed",
                    f"Cannot change file origin because source catalog {folder} "
                    "is outside allowed writable folders.",
                )

    groups = _group_file_ids_by_person(
        file_ids, owners, person_names, scanned, registry
    )
    multi_person = len(groups) > 1
    applied: list[str] = []
    for index, (pid, label, group_fids) in enumerate(groups):
        try:
            prepared, affected_folders = prepare_origin_updates(
                group_fids, origin, scanned, guard
            )
            for item in prepared:
                save_catalog(item)
            refresh_mygenomes_overlays(
                scanned,
                [pid] if pid is not None else (),
                guard,
                folders=affected_folders,
            )
            all_overlays = scanned.all_overlays()
            for fid in group_fids:
                if (
                    explicit_catalog_origin(scanned.locations[fid], all_overlays)
                    == origin
                ):
                    registry.origins.pop(fid, None)
                else:
                    registry.origins[fid] = origin
            write_registry()
        except (OSError, RequestError) as error:
            unapplied = [item_label for _, item_label, _ in groups[index:]]
            raise _batch_failure_error(
                error, applied, unapplied, multi_person=multi_person
            ) from error
        applied.append(label)


def _apply_person_unlist(
    pid: str | None,
    group_fids: list[str],
    scanned: ResolvedScan,
    registry: Registry,
    guard: PathGuard,
    write_registry: Callable[[], None],
    *,
    catalog_fids: Collection[str] = (),
) -> None:
    if not group_fids:
        if catalog_fids:
            _drop_registry_primary(pid, set(catalog_fids), registry)
            write_registry()
        return
    folder = scanned.person_folders.get(pid) if pid is not None else None
    paths = [scanned.locations[fid] for fid in group_fids]
    captured, prepared = (
        prepare_mygenomes_unlist(folder, guard, pid, paths)
        if pid is not None
        else ({}, None)
    )
    temp_lab_guards: list[str] = []
    if prepared is not None and folder is not None:
        all_overlays = scanned.all_overlays()
        for fid in group_fids:
            path = scanned.locations[fid]
            captured_cat = captured.get(path_key(path), {}).get("catalog")
            captured_lab = (
                isinstance(captured_cat, dict) and captured_cat.get("origin") == "lab"
            )
            if (
                not path.is_relative_to(folder)
                and (
                    explicit_catalog_origin(path, all_overlays) == "lab" or captured_lab
                )
                and registry.origins.get(fid) != "lab"
            ):
                registry.origins[fid] = "lab"
                temp_lab_guards.append(fid)
        if temp_lab_guards:
            write_registry()
    if prepared is not None:
        save_catalog(prepared)
        if pid is not None:
            refresh_mygenomes_overlays(scanned, [pid], guard)
    pre_primary: dict[str, str] = {}
    if pid is not None:
        edit: Any = registry.people.get(pid)
        if edit and "primary" in edit:
            pre_primary = dict(edit["primary"])
    for fid in group_fids:
        record = captured.get(path_key(scanned.locations[fid]))
        held_slots: list[str] = []
        held_mate: dict[str, str] = {}
        if pid is not None and pre_primary:
            held_slots = [slot for slot, target in pre_primary.items() if target == fid]
            for slot in held_slots:
                mate_slot = _fastq_mate_slot(slot)
                if mate_slot is not None and (mate_fid := pre_primary.get(mate_slot)):
                    held_mate[mate_slot] = mate_fid
        vis_entry: Visibility = {
            "location": str(scanned.locations[fid]),
            "hidden": True,
        }
        if record is not None:
            vis_entry["mygenomes"] = record
        if held_slots and pid is not None:
            primary_record: RemovedPrimaryRecord = {
                "person_id": pid,
                "slots": held_slots,
            }
            if held_mate:
                primary_record["mate"] = held_mate
            vis_entry["primary"] = primary_record
        registry.visibility[fid] = vis_entry
    _drop_registry_primary(pid, {*group_fids, *catalog_fids}, registry)
    for fid in temp_lab_guards:
        registry.origins.pop(fid, None)
    write_registry()


def _drop_registry_primary(
    pid: str | None, unlisted: set[str], registry: Registry
) -> None:
    if pid is None:
        return
    edit = registry.people.get(pid)
    if edit and "primary" in edit:
        updated = dict(edit["primary"])
        r1_unlisted = updated.get("fastq_r1") in unlisted
        for slot, target in list(updated.items()):
            if target in unlisted:
                updated.pop(slot, None)
        if r1_unlisted:
            updated.pop("fastq_r2", None)
        edit["primary"] = updated


def _apply_person_restore(
    pid: str | None,
    group_fids: list[str],
    scanned: ResolvedScan,
    registry: Registry,
    max_records: int,
    guard: PathGuard,
    write_registry: Callable[[], None],
) -> None:
    if not group_fids:
        write_registry()
        return
    folder = scanned.person_folders.get(pid) if pid is not None else None
    restores = [
        (scanned.locations[fid], registry.visibility[fid].get("mygenomes"))
        for fid in group_fids
    ]
    synced = False
    if pid is not None:
        prepared, synced = prepare_mygenomes_restore_files(folder, guard, restores)
        if prepared is not None:
            save_catalog(prepared)
        if prepared is not None or synced:
            refresh_mygenomes_overlays(scanned, [pid], guard)
    restoring = set(group_fids)
    for fid in group_fids:
        saved_entry = registry.visibility[fid]
        saved_primary: RemovedPrimaryRecord | None = saved_entry.get("primary")
        if saved_primary is not None:
            _restore_registry_primary_slots(
                fid, saved_primary, scanned, registry, max_records, restoring
            )
        if fid in scanned.visibility_only:
            saved_entry["hidden"] = False
            saved_entry.pop("mygenomes", None)
            saved_entry.pop("primary", None)
        else:
            del registry.visibility[fid]
    if synced and pid is not None and pid in scanned.overlays:
        clear_synced_person_override(registry, pid, "primary")
    write_registry()


def apply_visibility_batch(
    file_ids: list[str],
    listed: bool,
    library: Library,
    scanned: ResolvedScan,
    registry: Registry,
    max_records: int,
    guard: PathGuard,
    write_registry: Callable[[], None],
    *,
    mygenomes_root: Path | None = None,
) -> None:
    """Validate and apply batch unlist/restore one person at a time.

    Files of a shared My Genomes entry are hidden in its ``genome-config.toml``
    (keeping their catalog provenance); others use ``library.json``.
    """
    catalog_people = (
        scanned.catalog.entries_by_person.keys() if scanned.catalog else frozenset()
    )
    person_names: dict[str, str] = {
        person["id"]: person["name"] for person in library["people"]
    }
    if not listed:
        valid: dict[str, str | None] = {
            file["id"]: None for file in library["unassigned"]
        }
        for person in library["people"]:
            for file in person["files"]:
                valid[file["id"]] = person["id"]
        if any(fid not in valid for fid in file_ids):
            raise RequestError(404, "not_found", "This file is no longer available.")
        new_keys = sum(fid not in registry.visibility for fid in file_ids)
        if len(registry.visibility) + new_keys > max_records:
            raise RequestError(
                409, "conflict", "This library has reached its edit limit."
            )
        groups = _group_file_ids_by_person(
            file_ids, valid, person_names, scanned, registry
        )
        multi_person = len(groups) > 1
        applied: list[str] = []
        for index, (pid, label, group_fids) in enumerate(groups):
            try:
                in_catalog = (
                    sync_catalog_visibility(mygenomes_root, group_fids, False, scanned)
                    if pid in catalog_people
                    else set()
                )
                for fid in in_catalog:
                    registry.visibility.pop(fid, None)
                _apply_person_unlist(
                    pid,
                    [fid for fid in group_fids if fid not in in_catalog],
                    scanned,
                    registry,
                    guard,
                    write_registry,
                    catalog_fids=in_catalog,
                )
            except (OSError, RequestError) as error:
                unapplied = [item_label for _, item_label, _ in groups[index:]]
                raise _batch_failure_error(
                    error, applied, unapplied, multi_person=multi_person
                ) from error
            applied.append(label)
        return

    unlisted_ids = {file["id"] for file in library["unlisted"]}
    if any(fid not in unlisted_ids for fid in file_ids):
        raise RequestError(404, "not_found", "This file is no longer available.")
    restore_owners: dict[str, str | None] = {}
    for fid in file_ids:
        saved_entry = registry.visibility.get(fid)
        saved_record: RemovedCatalogRecord | None = (
            saved_entry.get("mygenomes") if saved_entry is not None else None
        )
        pid = saved_record.get("person_id") if saved_record else None
        if pid is None and fid in scanned.files:
            pid = scanned.files[fid][1]
        restore_owners[fid] = pid
    groups = _group_file_ids_by_person(
        file_ids, restore_owners, person_names, scanned, registry
    )
    multi_person = len(groups) > 1
    applied = []
    catalog_hidden = scanned.catalog.hidden if scanned.catalog else set()
    for index, (pid, label, group_fids) in enumerate(groups):
        try:
            sync_catalog_visibility(
                mygenomes_root,
                [fid for fid in group_fids if fid in catalog_hidden],
                True,
                scanned,
            )
            _apply_person_restore(
                pid,
                [fid for fid in group_fids if fid in registry.visibility],
                scanned,
                registry,
                max_records,
                guard,
                write_registry,
            )
        except (OSError, RequestError) as error:
            unapplied = [item_label for _, item_label, _ in groups[index:]]
            raise _batch_failure_error(
                error, applied, unapplied, multi_person=multi_person
            ) from error
        applied.append(label)


def sync_deleted_output_catalogs(
    person_id: str,
    paths: list[Path],
    scanned: ResolvedScan,
    guard: PathGuard,
) -> None:
    """Best-effort sync of deleted output paths across owner and source catalogs."""
    by_folder: dict[str, tuple[Path, dict[str, Path]]] = {}
    for path in paths:
        for folder in _catalog_folders_for_path(path, person_id, scanned):
            bucket = by_folder.setdefault(path_key(folder), (folder, {}))[1]
            bucket[path_key(path)] = path
    affected_folders: list[Path] = []
    for folder, paths_map in by_folder.values():
        affected_folders.append(folder)
        sync_mygenomes_remove_files(
            folder, guard, list(paths_map.values()), best_effort=True
        )
    refresh_mygenomes_overlays(scanned, [person_id], guard, folders=affected_folders)


__all__ = [
    "MyGenomesOverlay",
    "OverlayReadResult",
    "PreparedCatalogSave",
    "PrimaryUpdate",
    "RemovedCatalogRecord",
    "RemovedPrimaryRecord",
    "SidecarStamp",
    "SourceOverlayDiscovery",
    "VerifiedFile",
    "_load_mygenomes_entry",
    "_save_mygenomes_entry",
    "apply_job_origins",
    "apply_origin_batch",
    "apply_primary_marks",
    "apply_visibility_batch",
    "capture_mygenomes_removal",
    "clear_synced_person_override",
    "commit_person_edit",
    "commit_primary_update",
    "delete_verified_outputs",
    "destructive_removal_blocker",
    "discover_source_overlays",
    "effective_origin",
    "explicit_catalog_origin",
    "file_primary_slot",
    "is_protected_catalog_file",
    "mutate_primary",
    "prepare_mygenomes_origins",
    "prepare_mygenomes_person",
    "prepare_mygenomes_primary",
    "prepare_mygenomes_remove_files",
    "prepare_mygenomes_restore_files",
    "prepare_mygenomes_unlist",
    "prepare_origin_updates",
    "read_existing_mygenomes_overlay",
    "read_existing_mygenomes_overlay_status",
    "read_mygenomes_overlay",
    "read_mygenomes_overlay_status",
    "refresh_mygenomes_overlays",
    "removable_outputs_list",
    "removable_outputs_plan",
    "removable_outputs_version",
    "save_catalog",
    "sync_deleted_output_catalogs",
    "sync_mygenomes_origins",
    "sync_mygenomes_person",
    "sync_mygenomes_primary",
    "sync_mygenomes_remove_files",
    "sync_mygenomes_restore_files",
    "unlink_verified_file",
    "verified_indexes",
    "verify_regular_file_in_root",
]

"""Registry metadata mutation helpers and MyGenomes synchronization facade."""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypedDict

from wgsextract_cli.core.genome_library import GENOME_CONFIG_KEYS
from wgsextract_cli.core.mygenomes.catalog import path_key
from wgsextract_cli.core.mygenomes.files import Origin
from wgsextract_cli.core.mygenomes.plan import primary_slot

from .library_lineage import LibraryIdentity, LibraryResult
from .library_mygenomes import (
    _FASTQ_PRIMARY_SLOTS,
    MyGenomesOverlay,
    PrimaryUpdate,
    RemovedCatalogRecord,
    _are_fastq_mates,
    _fastq_mate_slot,
    _load_mygenomes_entry,
    _save_mygenomes_entry,
    capture_mygenomes_removal,
    effective_origin,
    read_mygenomes_overlay,
    sync_mygenomes_origins,
    sync_mygenomes_person,
    sync_mygenomes_primary,
    sync_mygenomes_remove_files,
    sync_mygenomes_restore_files,
)
from .library_outputs import (
    SidecarStamp,
    VerifiedFile,
    delete_verified_outputs,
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
    from .library_registry import Registry, ResolvedScan, Visibility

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
    scanned: ResolvedScan, person_ids: Iterable[str], guard: PathGuard
) -> None:
    """Reload affected overlays after TOML sync, retaining checked file stamps."""
    for pid in set(person_ids):
        folder = scanned.person_folders.get(pid)
        if folder is None:
            continue
        overlay = read_mygenomes_overlay(folder, guard)
        if overlay is None:
            scanned.overlays.pop(pid, None)
        else:
            scanned.overlays[pid] = overlay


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
    overlay = scanned.overlays.get(person["id"])
    for result in results(identities.keys()):
        matched = identities.get(result.output)
        if matched is None or matched["id"] in registry.origins:
            continue
        if (
            overlay
            and overlay.origin_by_path.get(path_key(scanned.locations[matched["id"]]))
            == "lab"
        ):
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
    return PrimaryUpdate(path=path, mate_path=mate_path, clear_fastq_r2=clear_fastq_r2)


def mutate_origins(
    file_ids: list[str],
    origin: Origin,
    library: Library,
    scanned: ResolvedScan,
    registry: Registry,
    max_records: int,
) -> dict[str, list[tuple[Path, Origin]]]:
    """Validate and store lab/generated origin toggles; return per-person sync map."""
    owners: dict[str, str | None] = {
        file["id"]: scanned.files[file["id"]][1] for file in library["unassigned"]
    }
    for person in library["people"]:
        for file in person["files"]:
            owners[file["id"]] = person["id"]
    if any(fid not in owners for fid in file_ids):
        raise RequestError(404, "not_found", "This file is no longer available.")
    new_keys = sum(fid not in registry.origins for fid in file_ids)
    if len(registry.origins) + new_keys > max_records:
        raise RequestError(409, "conflict", "This library has reached its edit limit.")
    by_person: dict[str, list[tuple[Path, Origin]]] = {}
    for fid in file_ids:
        registry.origins[fid] = origin
        if (pid := owners[fid]) is not None:
            by_person.setdefault(pid, []).append((scanned.locations[fid], origin))
    return by_person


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


def mutate_visibility_batch(
    file_ids: list[str],
    listed: bool,
    library: Library,
    scanned: ResolvedScan,
    registry: Registry,
    max_records: int,
    guard: PathGuard,
) -> tuple[
    dict[str, list[Path]],
    dict[str, list[tuple[Path, RemovedCatalogRecord | None]]],
]:
    """Validate and apply batch visibility changes.

    Returns ``(unlisted_by_person, restored_by_person)`` for MyGenomes TOML sync.
    """
    valid: dict[str, str | None]
    if listed:
        valid = {file["id"]: None for file in library["unlisted"]}
    else:
        valid = {file["id"]: None for file in library["unassigned"]}
        for person in library["people"]:
            for file in person["files"]:
                valid[file["id"]] = person["id"]
    if any(fid not in valid for fid in file_ids):
        raise RequestError(404, "not_found", "This file is no longer available.")
    if not listed:
        new_keys = sum(fid not in registry.visibility for fid in file_ids)
        if len(registry.visibility) + new_keys > max_records:
            raise RequestError(
                409, "conflict", "This library has reached its edit limit."
            )
    unlisted_by_person: dict[str, list[Path]] = {}
    restored_by_person: dict[str, list[tuple[Path, RemovedCatalogRecord | None]]] = {}
    if not listed:
        per_person_fids: dict[str, list[str]] = {}
        for fid in file_ids:
            if (pid := valid[fid]) is not None:
                per_person_fids.setdefault(pid, []).append(fid)
        captured: dict[str, RemovedCatalogRecord] = {}
        pre_reg_primary: dict[str, dict[str, str]] = {}
        for pid, fids in per_person_fids.items():
            captured.update(
                capture_mygenomes_removal(
                    scanned.person_folders.get(pid),
                    guard,
                    pid,
                    [scanned.locations[fid] for fid in fids],
                )
            )
            edit: Any = registry.people.get(pid)
            if edit and "primary" in edit:
                pre_reg_primary[pid] = dict(edit["primary"])
        for fid in file_ids:
            record = captured.get(path_key(scanned.locations[fid]))
            held_slots: list[str] = []
            held_mate: dict[str, str] = {}
            pid = valid[fid]
            if pid is not None:
                unlisted_by_person.setdefault(pid, []).append(scanned.locations[fid])
                if pre_primary := pre_reg_primary.get(pid):
                    held_slots = [
                        slot for slot, target in pre_primary.items() if target == fid
                    ]
                    for slot in held_slots:
                        mate_slot = _fastq_mate_slot(slot)
                        if mate_slot is not None and (
                            mate_fid := pre_primary.get(mate_slot)
                        ):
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
        for pid, fids in per_person_fids.items():
            edit = registry.people.get(pid)
            if not edit or "primary" not in edit:
                continue
            unlisted_set = set(fids)
            updated = dict(edit["primary"])
            r1_unlisted = updated.get("fastq_r1") in unlisted_set
            for slot, target in list(updated.items()):
                if target in unlisted_set:
                    updated.pop(slot, None)
            if r1_unlisted:
                updated.pop("fastq_r2", None)
            edit["primary"] = updated
        return unlisted_by_person, restored_by_person

    restoring = set(file_ids)
    for fid in file_ids:
        saved_entry = registry.visibility[fid]
        saved_record: RemovedCatalogRecord | None = saved_entry.get("mygenomes")
        saved_primary: RemovedPrimaryRecord | None = saved_entry.get("primary")
        if saved_primary is not None:
            _restore_registry_primary_slots(
                fid, saved_primary, scanned, registry, max_records, restoring
            )
        pid = saved_record.get("person_id") if saved_record else None
        if pid is None and fid in scanned.files:
            pid = scanned.files[fid][1]
        if pid is not None:
            restored_by_person.setdefault(pid, []).append(
                (scanned.locations[fid], saved_record)
            )
        if fid in scanned.visibility_only:
            saved_entry["hidden"] = False
            saved_entry.pop("mygenomes", None)
            saved_entry.pop("primary", None)
        else:
            del registry.visibility[fid]
    return unlisted_by_person, restored_by_person


__all__ = [
    "MyGenomesOverlay",
    "PrimaryUpdate",
    "RemovedCatalogRecord",
    "RemovedPrimaryRecord",
    "SidecarStamp",
    "VerifiedFile",
    "_load_mygenomes_entry",
    "_save_mygenomes_entry",
    "apply_job_origins",
    "apply_primary_marks",
    "capture_mygenomes_removal",
    "clear_synced_person_override",
    "delete_verified_outputs",
    "effective_origin",
    "file_primary_slot",
    "mutate_origins",
    "mutate_primary",
    "mutate_visibility_batch",
    "read_mygenomes_overlay",
    "refresh_mygenomes_overlays",
    "removable_outputs_list",
    "removable_outputs_plan",
    "removable_outputs_version",
    "sync_mygenomes_origins",
    "sync_mygenomes_person",
    "sync_mygenomes_primary",
    "sync_mygenomes_remove_files",
    "sync_mygenomes_restore_files",
    "unlink_verified_file",
    "verified_indexes",
    "verify_regular_file_in_root",
]

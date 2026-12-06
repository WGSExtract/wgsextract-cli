"""MyGenomes metadata synchronization and symlink-safe output deletion for the library."""

from __future__ import annotations

import logging
import os
import stat
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from wgsextract_cli.core.config import mygenomes_library
from wgsextract_cli.core.folder_scope import is_network_path
from wgsextract_cli.core.genome_library import GENOME_CONFIG_NAME
from wgsextract_cli.core.mygenomes.catalog import Entry, load_entry, path_key
from wgsextract_cli.core.mygenomes.files import (
    Origin,
    generated_origin,
    indexes_of,
)
from wgsextract_cli.core.mygenomes.plan import (
    add_files,
    catalog_file,
    primary_slot,
    remove_files,
    set_entry_metadata,
    set_origin,
    set_primary,
)
from wgsextract_cli.core.utils import UsageError, WGSExtractError

from .library import _linked, file_stamp
from .library_browse import _directory, _entry_info, canonical_library_scope
from .library_lineage import LibraryIdentity, LibraryResult
from .operations import PathGuard, RequestError
from .transport import (
    GenomeKind,
    Library,
    LibraryFile,
    LibraryPerson,
    LibraryRemovableFile,
)

if TYPE_CHECKING:
    from .library_registry import Registry, ResolvedScan

_KIND_TO_ROLE: dict[str, str] = {
    "BAM": "alignment",
    "CRAM": "alignment",
    "VCF": "vcf",
    "gVCF": "vcf",
    "FASTQ": "fastq",
    "RAW": "microarray",
}
_MAX_CONFIG_BYTES = 1 << 20


@dataclass(frozen=True)
class MyGenomesOverlay:
    """Read-only view of an entry's ``genome-config.toml`` metadata."""

    folder: Path
    first_tested: str
    created: bool
    primary_by_path: dict[str, str]
    origin_by_path: dict[str, Origin]


@dataclass(frozen=True)
class VerifiedFile:
    """A regular, non-symlink file verified under an allowed root."""

    root: Path
    parts: tuple[str, ...]
    path: Path
    info: os.stat_result


def file_primary_slot(kind: GenomeKind, path: Path) -> str | None:
    """Map a server ``LibraryFile`` kind and path to a MyGenomes primary slot."""
    role = _KIND_TO_ROLE.get(kind, "other")
    return primary_slot(role, path)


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


def _dir_inside_scope(folder: Path, scope: PathGuard) -> bool:
    if not folder.is_absolute() or not scope.allows(folder):
        return False
    for root in sorted(scope.roots, key=lambda item: len(item.parts), reverse=True):
        if is_network_path(str(root)):
            continue
        if folder.parts[: len(root.parts)] != root.parts:
            continue
        parts = folder.parts[len(root.parts) :]
        if any(not part or part in {".", ".."} or "\0" in part for part in parts):
            return False
        try:
            with _directory(root, parts):
                return True
        except RequestError:
            return False
    return False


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


def unlink_verified_file(
    target: VerifiedFile,
    guard: PathGuard,
    *,
    expected_stamp: tuple[int, ...] | None = None,
) -> None:
    """Unlink ``target`` without following symlinks and verifying its file identity."""
    scope = canonical_library_scope(guard)
    if not scope.allows(target.path):
        raise RequestError(
            403,
            "path_not_allowed",
            "Refusing to delete a file outside allowed folders.",
        )
    try:
        with _directory(target.root, target.parts[:-1]) as parent:
            info = _entry_info(parent, target.parts[-1])
            if _linked(info) or not stat.S_ISREG(info.st_mode):
                raise RequestError(
                    403,
                    "path_not_allowed",
                    "Refusing to delete a symbolic link or non-regular file.",
                )
            stamp = file_stamp(info)
            if expected_stamp is not None and stamp != expected_stamp:
                raise RequestError(
                    409,
                    "library_changed",
                    "The file changed before deletion. Refresh and review it again.",
                )
            if isinstance(parent, int):
                os.unlink(target.parts[-1], dir_fd=parent)
            else:
                (parent / target.parts[-1]).unlink()
    except RequestError:
        raise
    except FileNotFoundError:
        raise RequestError(
            409,
            "library_changed",
            "The file changed before deletion. Refresh and review it again.",
        ) from None
    except OSError as error:
        raise RequestError(
            500, "delete_failed", f"Could not delete {target.path.name}: {error}"
        ) from None


def _mygenomes_root(scope: PathGuard) -> Path | None:
    try:
        raw = mygenomes_library()
    except (OSError, ValueError):
        return None
    if not raw:
        return None
    candidate = Path(raw).expanduser().absolute()
    if not candidate.is_dir() or not _dir_inside_scope(candidate, scope):
        return None
    return candidate


def _load_mygenomes_entry(folder: Path | None, guard: PathGuard) -> Entry | None:
    """Load an existing MyGenomes entry for ``folder`` if it is safely inside ``guard``."""
    if folder is None:
        return None
    scope = canonical_library_scope(guard)
    if not _dir_inside_scope(folder, scope):
        return None
    config = folder / GENOME_CONFIG_NAME
    mg_root = _mygenomes_root(scope)
    in_mg_library = (
        mg_root is not None and folder != mg_root and folder.is_relative_to(mg_root)
    )
    has_config = False
    try:
        verified = verify_regular_file_in_root(config, scope)
        has_config = verified.info.st_size <= _MAX_CONFIG_BYTES
    except RequestError:
        has_config = False
    if not has_config and not in_mg_library:
        return None
    entry_id = (
        folder.relative_to(mg_root).as_posix()
        if in_mg_library and mg_root is not None
        else folder.name
    )
    try:
        return load_entry(folder, entry_id)
    except (OSError, ValueError, WGSExtractError):
        return None


def read_mygenomes_overlay(
    folder: Path | None, guard: PathGuard
) -> MyGenomesOverlay | None:
    """Read ``genome-config.toml`` metadata for a scanned person folder."""
    mg_entry = _load_mygenomes_entry(folder, guard)
    if mg_entry is None:
        return None
    return MyGenomesOverlay(
        folder=mg_entry.folder,
        first_tested=mg_entry.first_tested,
        created=bool(mg_entry.created),
        primary_by_path={
            slot: path_key(path) for slot, path in mg_entry.primary.items()
        },
        origin_by_path={path_key(f.path): f.origin for f in mg_entry.files},
    )


def effective_origin(
    file_id: str,
    path: Path,
    registry_origins: Mapping[str, Origin],
    overlay: MyGenomesOverlay | None,
    *,
    from_job: bool = False,
) -> Origin:
    """Determine whether a file is ``lab`` or ``generated``."""
    if file_id in registry_origins:
        return registry_origins[file_id]
    if overlay is not None:
        key = path_key(path)
        if key in overlay.origin_by_path:
            return overlay.origin_by_path[key]
        if path.is_relative_to(overlay.folder):
            return "generated" if (overlay.created or generated_origin(path)) else "lab"
    if from_job or generated_origin(path):
        return "generated"
    return "lab"


def sync_mygenomes_person(
    folder: Path | None,
    guard: PathGuard,
    *,
    name: str | None = None,
    first_tested: str | None = None,
) -> None:
    """Sync person name/first_tested edits into ``genome-config.toml`` when applicable."""
    mg_entry = _load_mygenomes_entry(folder, guard)
    if mg_entry is None:
        return
    try:
        set_entry_metadata(mg_entry, name=name, first_tested=first_tested)
        mg_entry.save()
    except (OSError, UsageError, WGSExtractError) as error:
        logging.debug(f"Could not sync MyGenomes metadata for {folder}: {error}")


def sync_mygenomes_primary(folder: Path | None, guard: PathGuard, path: Path) -> None:
    """Sync primary/default file selection into ``genome-config.toml`` when applicable."""
    mg_entry = _load_mygenomes_entry(folder, guard)
    if mg_entry is None:
        return
    library_dir = mg_entry.folder.parent
    try:
        if mg_entry.find(path) is None and not path.absolute().is_relative_to(
            mg_entry.folder
        ):
            add_files(mg_entry, [catalog_file(path, library_dir, user=True)])
        set_primary(mg_entry, path, library=library_dir)
        mg_entry.save()
    except (OSError, UsageError, WGSExtractError) as error:
        logging.debug(f"Could not sync MyGenomes primary for {folder}: {error}")


def sync_mygenomes_origins(
    folder: Path | None,
    guard: PathGuard,
    updates: list[tuple[Path, Origin]],
) -> None:
    """Sync lab/generated origin toggles into ``genome-config.toml`` when applicable."""
    mg_entry = _load_mygenomes_entry(folder, guard)
    if mg_entry is None:
        return
    library_dir = mg_entry.folder.parent
    try:
        for path, origin in updates:
            if mg_entry.find(path) is None and not path.absolute().is_relative_to(
                mg_entry.folder
            ):
                add_files(mg_entry, [catalog_file(path, library_dir, user=True)])
            set_origin(mg_entry, path, origin, library_dir)
        mg_entry.save()
    except (OSError, UsageError, WGSExtractError) as error:
        logging.debug(f"Could not sync MyGenomes origins for {folder}: {error}")


def sync_mygenomes_remove_files(
    folder: Path | None, guard: PathGuard, paths: list[Path]
) -> None:
    """Sync file removals (unlisting) into ``genome-config.toml`` when applicable."""
    mg_entry = _load_mygenomes_entry(folder, guard)
    if mg_entry is None:
        return
    try:
        remove_files(mg_entry, paths)
        mg_entry.save()
    except (OSError, UsageError, WGSExtractError) as error:
        logging.debug(f"Could not sync MyGenomes file removal for {folder}: {error}")


def verified_indexes(path: Path, guard: PathGuard) -> list[VerifiedFile]:
    """Return existing index sidecars beside ``path`` verified in-root and non-symlink."""
    verified: list[VerifiedFile] = []
    for candidate in indexes_of(path):
        try:
            verified.append(verify_regular_file_in_root(candidate, guard))
        except RequestError:
            continue
    return verified


def removable_outputs_list(
    files: list[LibraryFile],
    locations: Mapping[str, Path],
    guard: PathGuard,
) -> list[LibraryRemovableFile]:
    """List verified generated output files (and verified index sidecars) for preview."""
    items: list[LibraryRemovableFile] = []
    for file in files:
        if file.get("origin") != "generated":
            continue
        path = locations.get(file["id"])
        if path is None:
            continue
        try:
            verified = verify_regular_file_in_root(path, guard)
        except RequestError:
            continue
        sidecars = verified_indexes(path, guard)
        items.append(
            LibraryRemovableFile(
                id=file["id"],
                name=file["name"],
                path=str(path),
                size_bytes=verified.info.st_size,
                indexes=[str(item.path) for item in sidecars],
            )
        )
    return items


def delete_verified_outputs(
    file_ids: list[str],
    person_files: Mapping[str, LibraryFile],
    locations: Mapping[str, Path],
    stamps: Mapping[str, tuple[int, ...]],
    guard: PathGuard,
) -> list[str]:
    """Validate every requested generated output before deleting any file on disk.

    Never deletes lab files, never follows symlinks, and never deletes outside
    allowed roots.
    """
    if not guard.allow_destructive:
        raise RequestError(
            403,
            "destructive",
            "Deleting generated outputs requires enabling confirmed removals "
            "(serve --allow-destructive).",
        )
    targets: list[tuple[VerifiedFile, tuple[int, ...], list[VerifiedFile]]] = []
    for file_id in file_ids:
        file = person_files.get(file_id)
        if file is None:
            raise RequestError(
                404, "not_found", "This generated output is no longer available."
            )
        if file.get("origin") != "generated":
            raise RequestError(
                403,
                "lab_file_protected",
                f"Cannot delete {file['name']}: lab and original files are never deleted.",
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
        sidecars = verified_indexes(path, guard)
        targets.append((verified, expected, sidecars))

    deleted: list[str] = []
    for verified, expected, sidecars in targets:
        unlink_verified_file(verified, guard, expected_stamp=expected)
        deleted.append(str(verified.path))
        for sidecar in sidecars:
            unlink_verified_file(
                sidecar, guard, expected_stamp=file_stamp(sidecar.info)
            )
            deleted.append(str(sidecar.path))
    return deleted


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
        if fid in by_id:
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
) -> Path:
    """Validate and store a primary-file update on ``registry``; return target path."""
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
    if person_id not in registry.people and len(registry.people) >= max_records:
        raise RequestError(409, "conflict", "This library has reached its edit limit.")
    person_edit = registry.people.setdefault(person_id, {})
    primary = dict(person_edit.get("primary", {}))
    primary[slot] = file_id
    person_edit["primary"] = primary
    return path


def mutate_origins(
    file_ids: list[str],
    origin: Origin,
    library: Library,
    scanned: ResolvedScan,
    registry: Registry,
    max_records: int,
) -> dict[str, list[tuple[Path, Origin]]]:
    """Validate and store lab/generated origin toggles; return per-person sync map."""
    owners: dict[str, str | None] = {file["id"]: None for file in library["unassigned"]}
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


def mutate_visibility_batch(
    file_ids: list[str],
    listed: bool,
    library: Library,
    scanned: ResolvedScan,
    registry: Registry,
    max_records: int,
) -> dict[str, list[Path]]:
    """Validate and apply batch visibility changes; return per-person unlisted paths."""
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
    by_person: dict[str, list[Path]] = {}
    for fid in file_ids:
        if listed:
            if fid in scanned.visibility_only:
                registry.visibility[fid]["hidden"] = False
            else:
                del registry.visibility[fid]
        else:
            registry.visibility[fid] = {
                "location": str(scanned.locations[fid]),
                "hidden": True,
            }
            if (pid := valid[fid]) is not None:
                by_person.setdefault(pid, []).append(scanned.locations[fid])
                edit: Any = registry.people.get(pid)
                if edit and "primary" in edit:
                    edit["primary"] = {
                        slot: target
                        for slot, target in edit["primary"].items()
                        if target != fid
                    }
    return by_person

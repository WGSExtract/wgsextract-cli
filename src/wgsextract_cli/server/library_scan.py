"""Bounded, offline recursive folder scan reusing mygenomes proposal grouping."""

from __future__ import annotations

import os
import stat
import sys
from collections import Counter, deque
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import BinaryIO, Literal

from wgsextract_cli.core.dataless_io import without_dataless_materialization
from wgsextract_cli.core.mygenomes.facts import file_facts_from_stream
from wgsextract_cli.core.mygenomes.files import (
    BOOKKEEPING,
    ROLES,
    Origin,
    Role,
    generated_folder,
    generated_origin,
    is_index,
)
from wgsextract_cli.core.mygenomes.naming import id_tokens
from wgsextract_cli.core.mygenomes.scan import Found, Proposal, group_found
from wgsextract_cli.core.paths import dataless_read_refused, is_cloud_offline

from .library import _id, _kind, _linked, _reference_roots
from .library_browse import (
    MAX_PATH_DEPTH,
    MAX_PATH_LENGTH,
    _apple_path,
    _directory,
    _disallowed_link,
    _entry_info,
    _file_kind,
    _file_version,
    _fingerprint,
    _is_cloud_reparse,
    _online_only,
    _open_file,
    _same_file,
    _selection,
    _valid_part,
    canonical_library_scope,
)
from .library_people import may_be_header_template, reference_folder
from .library_registry import LibraryRegistry
from .operations import PathGuard, RequestError
from .transport import (
    GenomeKind,
    LibraryFolderScanFile,
    LibraryFolderScanProposal,
    LibraryFolderScanResult,
)

MAX_SCAN_DEPTH = 8
MAX_SCAN_ENTRIES = 10_000
MAX_SCAN_FILES = 500
_SKIP_DIRS = frozenset({"$RECYCLE.BIN", "System Volume Information"})
_KIND_TO_ROLE: dict[GenomeKind, Role] = {
    "BAM": "alignment",
    "CRAM": "alignment",
    "VCF": "vcf",
    "gVCF": "vcf",
    "FASTQ": "fastq",
    "RAW": "microarray",
    "dFASTA": "fasta",
    "unknown": "microarray",
}


@dataclass(frozen=True)
class _ScannedMeta:
    root_id: str
    rel_path: str
    rel_dir: tuple[str, ...]
    kind: GenomeKind
    file_version: str | None
    file_id: str
    online_only: bool = False


def _header_only_stream(stream: BinaryIO, path: Path, size: int) -> bool:
    if not may_be_header_template(path) or not 0 < size < 4096:
        return False
    head = stream.read(4096)
    stream.seek(0)
    for line in head.splitlines():
        if line.strip() and not line.lstrip().startswith(b"#"):
            columns = line.replace(b'"', b"").replace(b",", b"\t").lower().split()
            if not {b"rsid", b"chromosome", b"position"}.issubset(columns):
                return False
    return True


def _home_rel_dir(rel_dir: tuple[str, ...]) -> tuple[str, ...]:
    parts = list(rel_dir)
    while parts and generated_folder(Path(parts[-1])):
        parts.pop()
    return tuple(parts)


def _display_folder(
    files: list[Found], meta_by_id: dict[int, _ScannedMeta], root_label: str
) -> str:
    lab = [f for f in files if f.origin == "lab"] or files
    common = Counter(_home_rel_dir(meta_by_id[id(f)].rel_dir) for f in lab).most_common(
        1
    )[0][0]
    return PurePath(root_label, *common).as_posix() if common else root_label


def _is_reference_dir(
    candidate_dir: Path, root: Path, reference_roots: tuple[Path, ...]
) -> bool:
    if any(candidate_dir.is_relative_to(ref) for ref in reference_roots):
        return True
    for ancestor in (candidate_dir, *candidate_dir.parents):
        if reference_folder(ancestor):
            return True
        if ancestor == root:
            break
    return False


def _safe_stream_facts(
    stream: BinaryIO, name: str, role: Role, is_zip: bool
) -> dict[str, object]:
    try:
        stream.seek(0)
        return file_facts_from_stream(stream, name, role, archive=is_zip)
    except OSError as error:
        if dataless_read_refused(error):
            raise
        return {}


def _proposal_to_wire(
    proposal: Proposal,
    meta_by_id: dict[int, _ScannedMeta],
    root_label: str,
    assigned_by_file: dict[str, str],
    unlisted_ids: set[str],
    people_by_name: dict[str, list[str]],
) -> LibraryFolderScanProposal:
    ordered = sorted(
        proposal.files,
        key=lambda f: (f.origin != "lab", ROLES.index(f.role), f.path.name.lower()),
    )
    wire_files: list[LibraryFolderScanFile] = []
    assigned_counts: Counter[str] = Counter()
    for found in ordered:
        meta = meta_by_id[id(found)]
        existing_person = assigned_by_file.get(meta.file_id)
        if existing_person:
            assigned_counts[existing_person] += 1
        item = LibraryFolderScanFile(
            root=meta.root_id,
            path=meta.rel_path,
            name=found.path.name,
            kind=meta.kind,
            size_bytes=found.size,
            in_library=existing_person is not None,
            origin=found.origin,
        )
        if meta.file_version is not None:
            item["file_version"] = meta.file_version
        if meta.online_only:
            item["online_only"] = True
        if isinstance(build := found.facts.get("build"), str) and build:
            item["build"] = build
        if isinstance(vendor := found.facts.get("vendor"), str) and vendor:
            item["vendor"] = vendor
        if meta.file_id in unlisted_ids:
            item["unlisted"] = True
        if existing_person is not None:
            item["existing_person_id"] = existing_person
        wire_files.append(item)

    kind: Literal["genome", "microarray"] = (
        "microarray" if proposal.kind == "microarray" else "genome"
    )
    wire = LibraryFolderScanProposal(
        key=proposal.key,
        kind=kind,
        name=proposal.name,
        folder=_display_folder(ordered, meta_by_id, root_label),
        files=wire_files,
    )
    if proposal.sample_id:
        wire["sample_id"] = proposal.sample_id
    if proposal.names:
        wire["other_names"] = list(proposal.names)
    if assigned_counts:
        wire["existing_person_id"] = assigned_counts.most_common(1)[0][0]
    else:
        name_matches = people_by_name.get(proposal.name.casefold(), [])
        if len(name_matches) == 1:
            wire["existing_person_id"] = name_matches[0]
    return wire


@without_dataless_materialization()
def scan_folder(
    guard: PathGuard,
    browse_guard: PathGuard,
    registry: LibraryRegistry,
    root_id: str,
    relative: str,
    *,
    max_depth: int | None = None,
    max_entries: int | None = None,
    max_files: int | None = None,
) -> LibraryFolderScanResult:
    """Recursively scan one allowed folder and group files via mygenomes.scan."""
    depth_limit = MAX_SCAN_DEPTH if max_depth is None else max_depth
    entry_limit = MAX_SCAN_ENTRIES if max_entries is None else max_entries
    file_limit = MAX_SCAN_FILES if max_files is None else max_files
    root, start_parts = _selection(browse_guard, root_id, relative)
    browse_scope = canonical_library_scope(browse_guard)
    reference_roots = _reference_roots()
    root_label = root.name or "Allowed folder"
    folder_name = start_parts[-1] if start_parts else root_label

    found_items: list[Found] = []
    meta_by_id: dict[int, _ScannedMeta] = {}
    queue: deque[tuple[tuple[str, ...], int]] = deque([(start_parts, 0)])
    visited = 0
    truncated = False

    while queue:
        if visited >= entry_limit or len(found_items) >= file_limit:
            truncated = True
            break
        dir_parts, depth = queue.popleft()
        candidate_dir = root.joinpath(*dir_parts)
        if dir_parts != start_parts and _is_reference_dir(
            candidate_dir, root, reference_roots
        ):
            continue
        try:
            with _directory(root, dir_parts) as directory:
                if dir_parts == start_parts and _is_reference_dir(
                    candidate_dir, root, reference_roots
                ):
                    break
                with os.scandir(directory) as ls:
                    subdirs: list[tuple[str, tuple[str, ...]]] = []
                    for item in ls:
                        visited += 1
                        if visited > entry_limit:
                            truncated = True
                            break
                        if (
                            not _valid_part(item.name)
                            or item.name in BOOKKEEPING
                            or is_index(Path(item.name))
                        ):
                            continue
                        child_parts = (*dir_parts, item.name)
                        rel_path = "/".join(child_parts)
                        if (
                            len(child_parts) > MAX_PATH_DEPTH
                            or len(rel_path) > MAX_PATH_LENGTH
                        ):
                            truncated = True
                            continue
                        try:
                            item_info = item.stat(follow_symlinks=False)
                            if _linked(item_info):
                                continue
                            item_cloud_reparse = _is_cloud_reparse(item_info)
                            info = _entry_info(directory, item.name)
                            if _disallowed_link(info, cloud_reparse=item_cloud_reparse):
                                continue
                            if stat.S_ISDIR(info.st_mode):
                                if item.name in _SKIP_DIRS:
                                    continue
                                if depth >= depth_limit:
                                    truncated = True
                                    continue
                                subdirs.append((item.name.casefold(), child_parts))
                                continue
                            if not stat.S_ISREG(info.st_mode):
                                continue
                            online_only = is_cloud_offline(
                                item_info
                            ) or is_cloud_offline(info)
                            if online_only:
                                kind = _kind(Path(item.name), allow_read=False)
                            else:
                                kind = _file_kind(
                                    directory,
                                    root,
                                    child_parts,
                                    info,
                                    cloud_reparse=item_cloud_reparse,
                                )
                            if kind is None:
                                continue
                            if len(found_items) >= file_limit:
                                truncated = True
                                break
                            role = _KIND_TO_ROLE[kind]
                            is_zip = item.name.lower().endswith(".zip")
                            candidate_path = root.joinpath(*child_parts)
                            file_version: str | None
                            facts: dict[str, object]
                            if online_only:
                                file_version = None
                                facts = {}
                                actual_path = candidate_path
                                if sys.platform == "win32":
                                    actual_path = actual_path.resolve(strict=True)
                                    if not browse_guard.allows(
                                        actual_path
                                    ) or not _same_file(
                                        info,
                                        actual_path.lstat(),
                                        cloud_reparse=item_cloud_reparse,
                                    ):
                                        continue
                                elif sys.platform == "darwin":
                                    assert isinstance(directory, int)
                                    actual_path = _apple_path(directory) / item.name
                                    if not browse_scope.allows(
                                        actual_path
                                    ) or not _same_file(
                                        info,
                                        actual_path.lstat(),
                                        cloud_reparse=item_cloud_reparse,
                                    ):
                                        continue
                            else:
                                with _open_file(
                                    directory,
                                    root,
                                    child_parts,
                                    info,
                                    cloud_reparse=item_cloud_reparse,
                                ) as stream:
                                    if kind == "RAW" and _header_only_stream(
                                        stream, candidate_path, info.st_size
                                    ):
                                        continue
                                    fingerprint = _fingerprint(stream, info)
                                    file_version = _file_version(
                                        root, child_parts, info, fingerprint
                                    )
                                    actual_path = candidate_path
                                    if sys.platform == "win32":
                                        actual_path = actual_path.resolve(strict=True)
                                        if not browse_guard.allows(
                                            actual_path
                                        ) or not _same_file(
                                            info,
                                            actual_path.lstat(),
                                            cloud_reparse=item_cloud_reparse,
                                        ):
                                            continue
                                    elif sys.platform == "darwin":
                                        actual_path = _apple_path(stream.fileno())
                                        if not browse_scope.allows(
                                            actual_path
                                        ) or not _same_file(
                                            info,
                                            actual_path.lstat(),
                                            cloud_reparse=item_cloud_reparse,
                                        ):
                                            continue
                                    facts = _safe_stream_facts(
                                        stream, item.name, role, is_zip
                                    )
                            origin: Origin = (
                                "generated" if generated_origin(actual_path) else "lab"
                            )
                            found = Found(
                                path=actual_path,
                                role=role,
                                origin=origin,
                                archive=is_zip,
                                ids=id_tokens(item.name),
                                facts=facts,
                                size=info.st_size,
                                online_only=online_only,
                            )
                            found_items.append(found)
                            meta_by_id[id(found)] = _ScannedMeta(
                                root_id=root_id,
                                rel_path=rel_path,
                                rel_dir=dir_parts,
                                kind=kind,
                                file_version=file_version,
                                file_id=_id(actual_path),
                                online_only=online_only,
                            )
                        except (OSError, ValueError, RequestError) as error:
                            if dataless_read_refused(error):
                                raise _online_only(item.name) from error
                            continue
                    subdirs.sort(key=lambda pair: pair[0])
                    for _, child_parts in subdirs:
                        queue.append((child_parts, depth + 1))
        except RequestError as error:
            if dir_parts == start_parts or error.code == "file_online_only":
                raise
            continue
        except OSError:
            if dir_parts == start_parts:
                raise RequestError(
                    403, "path_not_allowed", "This location is not available."
                ) from None
            continue

    proposals = group_found(found_items)
    assigned_by_file, unlisted_ids, people_by_name = registry.known_state(
        guard, browse_guard
    )
    wire_proposals = [
        _proposal_to_wire(
            proposal,
            meta_by_id,
            root_label,
            assigned_by_file,
            unlisted_ids,
            people_by_name,
        )
        for proposal in proposals
    ]
    return LibraryFolderScanResult(
        root=root_id,
        path=relative,
        folder_name=folder_name,
        proposals=wire_proposals,
        file_count=len(found_items),
        truncated=truncated,
    )

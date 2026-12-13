"""Bounded, read-only inventory of allowed local folders."""

import errno
import hashlib
import math
import os
import shutil
import stat
import sys
import zlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from wgsextract_cli.core.alignment.metrics import DEPTH_SAMPLED
from wgsextract_cli.core.dataless_io import (
    OnlineOnlyError,
    without_dataless_materialization,
)
from wgsextract_cli.core.folder_scope import (
    is_disallowed_root_path,
    is_unc_share_path,
    open_resolved_dir_in_root,
    open_resolved_leaf_in_root,
    supports_safe_dir_fd_links,
)
from wgsextract_cli.core.mygenomes.not_genomes import (
    HEADER_TEMPLATE_BYTES,
    header_only,
    may_be_header_template,
    reference_folder,
    reference_roots,
)
from wgsextract_cli.core.paths import (
    dataless_read_refused,
    is_cloud_offline,
    is_reparse_link,
    same_stat_file,
    stat_identity_time_ns,
)

if sys.platform == "win32":
    from wgsextract_cli.core.windows_no_reparse import (
        on_local_drive,
        open_windows_viewer,
        windows_directory,
    )
from wgsextract_cli.core.quick_sex import SexEvidence
from wgsextract_cli.core.sample_state import WorkspaceState
from wgsextract_cli.core.sample_workspace import SampleWorkspace
from wgsextract_cli.core.sample_workspace_format import WORKSPACE_FILE, read_workspace

from .disk_reservations import DiskAmount, VolumeKey, VolumeLookup
from .library_people import (
    display_name,
    is_people_container,
    person_folder,
    unowned_processing_folder,
)
from .operations import PathGuard
from .transport import LibraryDisk, LibraryDisks, LibraryFile, LibraryPerson

FileKind = Literal["BAM", "CRAM", "VCF", "gVCF", "FASTQ", "RAW", "dFASTA", "unknown"]
MAX_DEPTH = 8
MAX_ENTRIES = 20_000
MAX_FILES = 2_000
MAX_WORKSPACE_BYTES = 1 << 20
_SUFFIXES: tuple[tuple[FileKind, tuple[str, ...]], ...] = (
    ("BAM", (".bam",)),
    ("CRAM", (".cram",)),
    ("gVCF", (".g.vcf", ".g.vcf.gz", ".g.vcf.bgz", ".gvcf", ".gvcf.gz", ".gvcf.bgz")),
    ("VCF", (".vcf", ".vcf.gz", ".vcf.bgz")),
    ("FASTQ", (".fastq", ".fq", ".fastq.gz", ".fq.gz", ".fastq.bgz", ".fq.bgz")),
    ("RAW", (".raw", ".raw.gz")),
    ("dFASTA", (".dfna", ".dfna.gz", ".dfna.bgz")),
)


def _id(path: Path) -> str:
    # Distinct filesystem entries can differ only by case, even on NTFS.
    return hashlib.sha256(os.fsencode(path)).hexdigest()


def _visible(name: str) -> bool:
    name = name.lower()
    return not (
        name.startswith((".", "~", "tmp-", "tmp_", "temp-", "temp_"))
        or name.endswith(("~", ".tmp", ".part", ".partial"))
        or name in {"tmp", "temp"}
        or any(marker in name for marker in (".tmp.", ".part.", ".partial.", ".temp."))
    )


def _read_head(path: Path) -> bytes:
    with path.open("rb") as stream:
        return stream.read(4096)


def _kind(
    path: Path,
    read_head: Callable[[Path], bytes] = _read_head,
    *,
    allow_read: bool = True,
) -> FileKind | None:
    name = path.name.lower()
    for kind, suffixes in _SUFFIXES:
        if name.endswith(suffixes):
            return kind
    gz_raw = name.endswith((".txt.gz", ".csv.gz", ".tsv.gz"))
    if not gz_raw and path.suffix.lower() not in {".txt", ".csv", ".tsv", ".zip"}:
        return None
    if not allow_read:
        return "unknown"
    if name.endswith(".zip"):
        return (
            "RAW"
            if name.startswith(
                (
                    "genome_",
                    "23andme",
                    "ancestrydna",
                    "myheritage",
                    "ftdna",
                    "livingdna",
                )
            )
            else None
        )
    raw_head = read_head(path)
    if gz_raw and raw_head[:2] == b"\x1f\x8b":
        try:
            raw_head = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(
                raw_head, 4096
            )
        except zlib.error:
            return None
    head = raw_head.lower()
    if any(
        vendor in head
        for vendor in (b"23andme", b"ancestrydna", b"myheritage", b"living dna")
    ):
        return "RAW"
    for line in head.splitlines():
        columns = line.replace(b'"', b"").lstrip(b"# ").replace(b",", b"\t").split()
        if {b"rsid", b"chromosome", b"position"}.issubset(columns) and (
            b"genotype" in columns or {b"allele1", b"allele2"}.issubset(columns)
        ):
            return "RAW"
    return None


def _header_only(path: Path, size: int) -> bool:
    if not may_be_header_template(path) or not 0 < size < HEADER_TEMPLATE_BYTES:
        return False
    return header_only(_read_head(path))


def is_linked(info: os.stat_result) -> bool:
    """Return True for symlinks and link or unknown Windows reparse points."""
    return is_reparse_link(info)


_linked = is_linked


def _file_info(path: Path, entry_info: os.stat_result) -> os.stat_result | None:
    """Resolve regular-file stat, tolerating Windows lstat zeroing cloud tags."""
    # Windows DirEntry.stat omits inode and device numbers, while lstat may zero
    # st_reparse_tag on verified non-link cloud reparse points.
    entry_cloud_reparse = bool(
        getattr(entry_info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ) and not _linked(entry_info)
    info = path.lstat() if sys.platform == "win32" else entry_info
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return None
    if _linked(info) and not (
        entry_cloud_reparse and getattr(info, "st_reparse_tag", 0) == 0
    ):
        return None
    return info


def _workspace(
    folder: Path, guard: PathGuard, *, read_facts: bool
) -> tuple[SampleWorkspace, WorkspaceState] | None:
    workspace = SampleWorkspace(folder)
    if not guard.allows(workspace.path):
        return None
    try:
        info = workspace.path.lstat()
    except OSError:
        return None
    if _linked(info) or not stat.S_ISREG(info.st_mode):
        return None
    if is_cloud_offline(info):
        return workspace, WorkspaceState({})
    doc = (
        read_workspace(workspace.path, max_bytes=MAX_WORKSPACE_BYTES)
        if read_facts and info.st_size <= MAX_WORKSPACE_BYTES
        else WorkspaceState({})
    )
    return workspace, doc


def _add_facts(
    file: LibraryFile, path: Path, workspace: SampleWorkspace, doc: WorkspaceState
) -> None:
    build = workspace.fact("build", path, doc=doc)
    if build and isinstance(build.value, str):
        file["build"] = build.value
    depth = workspace.fact("mean_coverage", path, doc=doc)
    if (
        depth
        and isinstance(depth.value, (float, int))
        and not isinstance(depth.value, bool)
    ):
        if 0 <= depth.value <= sys.float_info.max and math.isfinite(depth.value):
            file["depth"] = float(depth.value)
            if depth.method == DEPTH_SAMPLED:
                file["depth_estimated"] = True
    sex = workspace.fact("sex", path, doc=doc)
    if sex and isinstance(sex.value, str):
        file["sex"] = sex.value
        evidence = SexEvidence.from_fact(sex)
        file["sex_evidence"] = {
            "value": evidence.value,
            "method": evidence.method,
            "confidence": evidence.confidence,
            "declared": evidence.declared,
        }
    if detected := workspace.detected("sex", path, doc=doc):
        observed = SexEvidence.from_fact(detected)
        file["observed_sex"] = {
            "value": observed.value,
            "method": observed.method,
            "confidence": observed.confidence,
            "declared": False,
        }


@dataclass
class LibraryScan:
    people: list[LibraryPerson]
    unassigned: list[LibraryFile]
    stamps: dict[str, tuple[int, ...]]
    locations: dict[str, Path]
    truncated: bool
    # Each scanned person's folder and the allowed root it was found under.
    person_folders: dict[str, tuple[Path, Path]] = field(default_factory=dict)
    workspaces: dict[str, tuple[SampleWorkspace, WorkspaceState]] = field(
        default_factory=dict
    )


_KIND_ORDER: dict[str, int] = {
    "CRAM": 0,
    "BAM": 0,
    "FASTQ": 1,
    "gVCF": 2,
    "VCF": 2,
    "dFASTA": 3,
    "RAW": 3,
}


def file_order(file: LibraryFile) -> tuple[int, str, str, str]:
    """Alignments, then reads, variant calls and DNA-test files; top-level
    files before those in subfolders."""
    return (
        _KIND_ORDER.get(file["kind"], 4),
        file.get("folder", "").casefold(),
        file["name"].casefold(),
        file["id"],
    )


def file_stamp(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        stat_identity_time_ns(info),
    )


@contextmanager
def _open_scan_dir(
    root: Path, rel_parts: tuple[str, ...]
) -> Iterator[tuple[int | Path, tuple[str, ...], tuple[int, int]]]:
    """Open ``rel_parts`` under startup-approved ``root`` without re-resolving ``root``."""
    if is_disallowed_root_path(str(root)):
        raise OSError(errno.EACCES, "Disallowed scan root", str(root))
    if supports_safe_dir_fd_links():
        with open_resolved_dir_in_root(root, rel_parts) as (
            dir_fd,
            resolved_parts,
            _visited,
        ):
            info = os.fstat(dir_fd)
            yield dir_fd, resolved_parts, (info.st_dev, info.st_ino)
        return
    if sys.platform == "win32" and os.name == "nt":
        if on_local_drive(root):
            with windows_directory(root, rel_parts, pin=False):
                target = root.joinpath(*rel_parts)
                info = target.lstat()
                yield target, rel_parts, (info.st_dev, info.st_ino)
            return
        if is_unc_share_path(str(root)):
            target = root.joinpath(*rel_parts)
            # Check every component from root through rel_parts is a non-link directory.
            current = root
            info = current.lstat()
            if _linked(info) or not stat.S_ISDIR(info.st_mode):
                raise OSError(errno.ELOOP, "Root is a link", str(root))
            for part in rel_parts:
                current = current / part
                info = current.lstat()
                if _linked(info) or not stat.S_ISDIR(info.st_mode):
                    raise OSError(errno.ELOOP, "Directory is a link", str(current))
            yield target, rel_parts, (info.st_dev, info.st_ino)
            return
    raise OSError(errno.ENOSYS, "Safe directory scanning is unavailable", str(root))


def _read_head_pinned(
    parent_dir: int | Path,
    root: Path,
    target_parts: tuple[str, ...],
    info: os.stat_result,
) -> bytes:
    """Read up to 4096 bytes from the verified pinned target handle."""
    if sys.platform != "win32" and isinstance(parent_dir, int):
        fd = os.open(
            target_parts[-1],
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=parent_dir,
        )
        with os.fdopen(fd, "rb") as stream:
            finfo = os.fstat(fd)
            if not stat.S_ISREG(finfo.st_mode) or not os.path.samestat(info, finfo):
                raise OSError(errno.EIO, "Scanned file changed before sniffing")
            return stream.read(4096)
    if sys.platform == "win32" and os.name == "nt" and on_local_drive(root):
        with open_windows_viewer(root, target_parts) as stream:
            finfo = os.fstat(stream.fileno())
            if not stat.S_ISREG(finfo.st_mode) or not same_stat_file(info, finfo):
                raise OSError(errno.EIO, "Scanned file changed before sniffing")
            return stream.read(4096)
    target = root.joinpath(*target_parts)
    check = target.lstat()
    if _linked(check) or not stat.S_ISREG(check.st_mode):
        raise OSError(errno.ELOOP, "Scanned file is a link", str(target))
    return _read_head(target)


def _classify_scanned_file(
    display_path: Path,
    parent_dir: int | Path,
    root: Path,
    target_parts: tuple[str, ...],
    info: os.stat_result,
    *,
    online_only: bool,
) -> tuple[FileKind | None, bool]:
    """Classify a scanned regular file using a single pinned handle read when needed."""
    cached_head: list[bytes] = []

    def read_pinned(_path: Path) -> bytes:
        if not cached_head:
            cached_head.append(_read_head_pinned(parent_dir, root, target_parts, info))
        return cached_head[0]

    try:
        kind = _kind(display_path, read_pinned, allow_read=not online_only)
        if (
            not online_only
            and kind == "RAW"
            and may_be_header_template(display_path)
            and 0 < info.st_size < HEADER_TEMPLATE_BYTES
            and header_only(read_pinned(display_path))
        ):
            return None, False
    except OnlineOnlyError:
        return _kind(display_path, allow_read=False), True
    except OSError as error:
        if not dataless_read_refused(error):
            raise
        return _kind(display_path, allow_read=False), True
    return kind, online_only


@without_dataless_materialization()
def scan_library(
    guard: PathGuard,
    *,
    preview: bool = False,
    preview_allowed: Callable[[Path], bool] | None = None,
    preview_exclude: Path | None = None,
) -> LibraryScan:
    entry_limit = 1_000 if preview else MAX_ENTRIES
    people: dict[str, LibraryPerson] = {}
    unassigned: list[LibraryFile] = []
    stamps: dict[str, tuple[int, ...]] = {}
    locations: dict[str, Path] = {}
    person_folders: dict[str, tuple[Path, Path]] = {}
    workspaces: dict[str, tuple[SampleWorkspace, WorkspaceState]] = {}
    seen: set[str] = set()
    seen_real_dirs: set[tuple[int, int]] = set()
    pending_real: list[
        tuple[Path, int, tuple[SampleWorkspace, WorkspaceState] | None, Path]
    ] = [
        (root, 0, None, root)
        for root in sorted(guard.roots, key=lambda p: len(p.parts), reverse=True)
        if not is_disallowed_root_path(str(root))
    ]
    pending_linked: list[
        tuple[Path, int, tuple[SampleWorkspace, WorkspaceState] | None, Path]
    ] = []
    entries = files = 0
    truncated = False
    references = reference_roots()
    while (
        (pending_real or pending_linked) and entries < entry_limit and files < MAX_FILES
    ):
        folder, depth, inherited, root = (
            pending_real.pop() if pending_real else pending_linked.pop()
        )
        try:
            rel_parts = folder.relative_to(root).parts
        except ValueError:
            continue
        try:
            with _open_scan_dir(root, rel_parts) as (
                dir_handle,
                resolved_parts,
                dir_id,
            ):
                real_folder = root.joinpath(*resolved_parts)
                if preview_exclude is not None and (
                    folder.is_relative_to(preview_exclude)
                    or real_folder.is_relative_to(preview_exclude)
                ):
                    continue
                if preview_allowed is not None and not (
                    preview_allowed(folder) and preview_allowed(real_folder)
                ):
                    truncated = True
                    continue
                folder_id = _id(folder)
                if (
                    folder_id in seen
                    or dir_id in seen_real_dirs
                    or not guard.allows(folder)
                    or not guard.allows(real_folder)
                ):
                    continue
                seen.add(folder_id)
                seen_real_dirs.add(dir_id)
                if (
                    any(
                        folder.is_relative_to(ref) or real_folder.is_relative_to(ref)
                        for ref in references
                    )
                    or reference_folder(folder)
                    or reference_folder(real_folder)
                ):
                    continue
                workspace = (
                    _workspace(folder, guard, read_facts=not preview) or inherited
                )
                # A workspace can sit in a category folder (``Ken/cram/``); it still
                # supplies facts, but the person is found from it like any folder.
                start = workspace[0].folder if workspace else folder
                detected = person_folder(start, root)
                owner = detected or start
                assign_owner = detected is not None or (
                    not is_people_container(start)
                    and not any(
                        unowned_processing_folder(part)
                        for part in (root.name, *rel_parts)
                    )
                )
                # Only a recognised person folder gets a tidied name.
                owner_name = display_name(owner.name) if detected else owner.name
                person_id = _id(owner)
                subfolder = (
                    folder.relative_to(owner).as_posix() if folder != owner else ""
                )
                with os.scandir(dir_handle) as listing:
                    for entry in listing:
                        entries += 1
                        if entries > entry_limit or files >= MAX_FILES:
                            truncated = True
                            break
                        if not _visible(entry.name) or entry.name == WORKSPACE_FILE:
                            continue
                        path = folder / entry.name
                        if preview_allowed is not None and not preview_allowed(path):
                            truncated = True
                            continue
                        try:
                            entry_info = entry.stat(follow_symlinks=False)
                            if entry.is_symlink() or _linked(entry_info):
                                if not (
                                    supports_safe_dir_fd_links()
                                    and isinstance(dir_handle, int)
                                ):
                                    continue
                                with open_resolved_leaf_in_root(
                                    root, dir_handle, resolved_parts, entry.name
                                ) as (target_dir_fd, target_parts, target_info):
                                    if (
                                        not target_parts
                                        or stat.S_ISLNK(target_info.st_mode)
                                        or _linked(target_info)
                                    ):
                                        continue
                                    target = root.joinpath(*target_parts)
                                    if (
                                        preview_exclude is not None
                                        and target.is_relative_to(preview_exclude)
                                    ):
                                        continue
                                    if (
                                        preview_allowed is not None
                                        and not preview_allowed(target)
                                    ):
                                        truncated = True
                                        continue
                                    if stat.S_ISDIR(target_info.st_mode):
                                        if (
                                            target_info.st_dev,
                                            target_info.st_ino,
                                        ) in seen_real_dirs:
                                            continue
                                        if any(
                                            target.is_relative_to(ref)
                                            for ref in references
                                        ) or reference_folder(target):
                                            continue
                                        if depth < MAX_DEPTH:
                                            pending_linked.append(
                                                (path, depth + 1, workspace, root)
                                            )
                                        else:
                                            truncated = True
                                        continue
                                    if (
                                        not stat.S_ISREG(target_info.st_mode)
                                        or not guard.allows(path)
                                        or not guard.allows(target)
                                    ):
                                        continue
                                    if preview and not path.name.lower().endswith(
                                        _SUFFIXES[3][1]
                                    ):
                                        continue
                                    info = target_info
                                    online_only = is_cloud_offline(
                                        entry_info
                                    ) or is_cloud_offline(info)
                                    kind, online_only = _classify_scanned_file(
                                        path,
                                        target_dir_fd,
                                        root,
                                        target_parts,
                                        info,
                                        online_only=online_only,
                                    )
                            else:
                                if entry.is_dir(follow_symlinks=False):
                                    if depth < MAX_DEPTH:
                                        pending_real.append(
                                            (path, depth + 1, workspace, root)
                                        )
                                    else:
                                        truncated = True
                                    continue
                                if not entry.is_file(
                                    follow_symlinks=False
                                ) or not guard.allows(path):
                                    continue
                                if preview and not path.name.lower().endswith(
                                    _SUFFIXES[3][1]
                                ):
                                    continue
                                info_or_none = _file_info(
                                    real_folder / entry.name, entry_info
                                )
                                if info_or_none is None:
                                    continue
                                info = info_or_none
                                online_only = is_cloud_offline(
                                    entry_info
                                ) or is_cloud_offline(info)
                                kind, online_only = _classify_scanned_file(
                                    path,
                                    dir_handle,
                                    root,
                                    (*resolved_parts, entry.name),
                                    info,
                                    online_only=online_only,
                                )
                            if kind is None:
                                continue
                            if preview and (kind != "VCF" or online_only):
                                continue
                            file = LibraryFile(
                                id=_id(path),
                                name=entry.name,
                                kind=kind,
                                size_bytes=info.st_size,
                                status="online_only" if online_only else "ready",
                            )
                            if assign_owner and subfolder:
                                file["folder"] = subfolder
                            if not preview and not online_only and workspace:
                                _add_facts(file, path, *workspace)
                                workspaces[file["id"]] = workspace
                        except OSError:
                            truncated |= preview
                            continue
                        if assign_owner:
                            if person_id not in people:
                                people[person_id] = LibraryPerson(
                                    id=person_id, name=owner_name, files=[]
                                )
                                person_folders[person_id] = (owner, root)
                            people[person_id]["files"].append(file)
                        else:
                            unassigned.append(file)
                        stamps[file["id"]] = file_stamp(info)
                        locations[file["id"]] = path
                        files += 1
        except (OSError, ValueError):
            truncated |= preview
            continue
    for person in people.values():
        person["files"].sort(key=file_order)
    return LibraryScan(
        people=list(people.values()),
        unassigned=unassigned,
        stamps=stamps,
        locations=locations,
        truncated=truncated or bool(pending_real) or bool(pending_linked),
        person_folders=person_folders,
        workspaces=workspaces,
    )


def list_disks(
    guard: PathGuard, reservations: dict[VolumeKey, DiskAmount], unspecified: DiskAmount
) -> LibraryDisks:
    disks: list[LibraryDisk] = []
    seen: set[VolumeKey] = set()
    volumes = VolumeLookup()
    for root in guard.roots:
        if not guard.allows(root):
            continue
        device = volumes.of(root)
        if device is None or device in seen:
            continue
        try:
            usage = shutil.disk_usage(root)
        except OSError:
            continue
        seen.add(device)
        amount = reservations.get(device, DiskAmount()) + unspecified
        disks.append(
            LibraryDisk(
                id=_id(root),
                name=str(root),
                free_bytes=usage.free,
                total_bytes=usage.total,
                reserved_bytes=amount.total,
                known_reserved_bytes=amount.known,
                unestimated_jobs=amount.unknown_jobs,
            )
        )
    return LibraryDisks(disks=disks)

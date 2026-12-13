"""Bounded, read-only inventory of allowed local folders."""

import hashlib
import math
import os
import shutil
import stat
import sys
import time
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from wgsextract_cli.core.alignment.metrics import DEPTH_SAMPLED
from wgsextract_cli.core.dataless_io import without_dataless_materialization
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
    stat_identity_time_ns,
)
from wgsextract_cli.core.quick_sex import SexEvidence
from wgsextract_cli.core.sample_state import WorkspaceState
from wgsextract_cli.core.sample_workspace import SampleWorkspace
from wgsextract_cli.core.sample_workspace_format import WORKSPACE_FILE, read_workspace
from wgsextract_cli.policy import load_default_policy

from .disk_reservations import DiskAmount, VolumeKey, VolumeLookup
from .library_people import (
    display_name,
    is_people_container,
    person_folder,
    unowned_processing_folder,
)
from .operations import PathGuard
from .transport import LibraryDisk, LibraryDisks, LibraryFile, LibraryPerson

_LIBRARY_LIMITS = load_default_policy().limits.library
FileKind = Literal["BAM", "CRAM", "VCF", "gVCF", "FASTQ", "RAW", "dFASTA", "unknown"]
MAX_DEPTH = _LIBRARY_LIMITS.max_depth
MAX_ENTRIES = _LIBRARY_LIMITS.max_entries
MAX_FILES = _LIBRARY_LIMITS.max_files
MAX_WORKSPACE_BYTES = _LIBRARY_LIMITS.max_workspace_bytes
_RACY_MTIME_NS = 50_000_000 if os.name == "nt" else 10_000_000
_MAX_WATCHED_NON_GENOME = 256
_SNIFFED_SUFFIXES = (".txt", ".csv", ".tsv", ".txt.gz", ".csv.gz", ".tsv.gz")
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


def _workspace_with_stat(
    folder: Path, guard: PathGuard, *, read_facts: bool
) -> tuple[SampleWorkspace, WorkspaceState, os.stat_result] | None:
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
        return workspace, WorkspaceState({}), info
    doc = (
        read_workspace(workspace.path, max_bytes=MAX_WORKSPACE_BYTES)
        if read_facts and info.st_size <= MAX_WORKSPACE_BYTES
        else WorkspaceState({})
    )
    return workspace, doc, info


def _workspace(
    folder: Path, guard: PathGuard, *, read_facts: bool
) -> tuple[SampleWorkspace, WorkspaceState] | None:
    found = _workspace_with_stat(folder, guard, read_facts=read_facts)
    return (found[0], found[1]) if found is not None else None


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
    watched_dirs: dict[Path, tuple[int, ...] | None] = field(default_factory=dict)
    watched_files: dict[Path, tuple[int, ...]] = field(default_factory=dict)
    racy_dir_names: dict[Path, frozenset[str]] = field(default_factory=dict)
    racy_content_files: frozenset[Path] = field(default_factory=frozenset)
    reference_roots_used: tuple[Path, ...] = ()
    cacheable: bool = False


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


def stat_ctime_reliable() -> bool:
    """Whether pathname ``lstat()`` exposes kernel change time (not creation time)."""
    return os.name != "nt" and sys.platform != "win32"


def file_stamp(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        stat_identity_time_ns(info),
    )


def dir_cache_stamp(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev,
        info.st_ino,
        stat.S_IFMT(info.st_mode),
        info.st_mtime_ns,
        stat_identity_time_ns(info),
        info.st_nlink,
        int(_linked(info)),
    )


def file_cache_stamp(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev,
        info.st_ino,
        stat.S_IFMT(info.st_mode),
        info.st_size,
        info.st_mtime_ns,
        stat_identity_time_ns(info),
        int(is_cloud_offline(info)),
        int(_linked(info)),
        int(getattr(info, "st_flags", 0)),
        int(getattr(info, "st_file_attributes", 0)),
    )


WatchedFiles = dict[Path, tuple[int, ...] | None]


def lstat_file_stamp(path: Path) -> tuple[int, ...] | None:
    try:
        return file_cache_stamp(path.lstat())
    except OSError:
        return None


def watch_file(watched_files: WatchedFiles | None, path: Path) -> None:
    """Capture ``path``'s current lstat stamp when first inspected."""
    if watched_files is not None and path not in watched_files:
        watched_files[path] = lstat_file_stamp(path)


def _lstat_dir_stamp(path: Path) -> tuple[int, ...] | None:
    try:
        return dir_cache_stamp(path.lstat())
    except OSError:
        return None


@without_dataless_materialization()
def scan_library(
    guard: PathGuard,
    *,
    preview: bool = False,
    preview_allowed: Callable[[Path], bool] | None = None,
    preview_exclude: Path | None = None,
) -> LibraryScan:
    entry_limit = 1_000 if preview else MAX_ENTRIES
    track_cache = not preview and stat_ctime_reliable()
    scan_start_ns = time.time_ns() if track_cache else 0
    people: dict[str, LibraryPerson] = {}
    unassigned: list[LibraryFile] = []
    stamps: dict[str, tuple[int, ...]] = {}
    locations: dict[str, Path] = {}
    person_folders: dict[str, tuple[Path, Path]] = {}
    workspaces: dict[str, tuple[SampleWorkspace, WorkspaceState]] = {}
    watched_dirs: dict[Path, tuple[int, ...] | None] = {}
    watched_files: dict[Path, tuple[int, ...]] = {}
    racy_dir_names: dict[Path, frozenset[str]] = {}
    racy_content_files: set[Path] = set()
    watched_non_genome = 0
    cacheable = track_cache
    seen: set[str] = set()
    pending: list[
        tuple[Path, int, tuple[SampleWorkspace, WorkspaceState] | None, Path]
    ] = [
        (root, 0, None, root)
        for root in sorted(guard.roots, key=lambda p: len(p.parts), reverse=True)
    ]
    if track_cache:
        for root in guard.roots:
            watched_dirs.setdefault(root, _lstat_dir_stamp(root))
    entries = files = 0
    truncated = False
    references = reference_roots()
    while pending and entries < entry_limit and files < MAX_FILES:
        folder, depth, inherited, root = pending.pop()
        if preview_exclude is not None and folder.is_relative_to(preview_exclude):
            continue
        if preview_allowed is not None and not preview_allowed(folder):
            truncated = True
            continue
        folder_id = _id(folder)
        if folder_id in seen or not guard.allows(folder):
            continue
        seen.add(folder_id)
        folder_info: os.stat_result | None = None
        if track_cache:
            try:
                folder_info = folder.lstat()
            except OSError:
                watched_dirs[folder] = None
                cacheable = False
            else:
                watched_dirs[folder] = dir_cache_stamp(folder_info)
        if any(folder.is_relative_to(ref) for ref in references) or reference_folder(
            folder
        ):
            continue
        local_workspace = _workspace_with_stat(folder, guard, read_facts=not preview)
        if track_cache and local_workspace is not None:
            ws_obj, ws_doc, ws_info = local_workspace
            watched_files[ws_obj.path] = file_cache_stamp(ws_info)
            if (
                ws_doc.exists
                and not ws_doc.writable
                and (ws_doc.problem or "").startswith("unreadable:")
            ):
                cacheable = False
            if scan_start_ns - ws_info.st_mtime_ns < _RACY_MTIME_NS:
                racy_content_files.add(ws_obj.path)
        workspace = (
            (local_workspace[0], local_workspace[1])
            if local_workspace is not None
            else inherited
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
                for part in (root.name, *folder.relative_to(root).parts)
            )
        )
        # Only a recognised person folder gets a tidied name.
        owner_name = display_name(owner.name) if detected else owner.name
        person_id = _id(owner)
        subfolder = folder.relative_to(owner).as_posix() if folder != owner else ""
        folder_racy = (
            track_cache
            and folder_info is not None
            and scan_start_ns - folder_info.st_mtime_ns < _RACY_MTIME_NS
        )
        dir_names: list[str] | None = [] if folder_racy else None
        dir_truncated = False
        try:
            with os.scandir(folder) as listing:
                for entry in listing:
                    entries += 1
                    if entries > entry_limit or files >= MAX_FILES:
                        truncated = True
                        dir_truncated = True
                        break
                    if dir_names is not None:
                        dir_names.append(entry.name)
                    if not _visible(entry.name) or entry.name == WORKSPACE_FILE:
                        continue
                    path = folder / entry.name
                    if preview_allowed is not None and not preview_allowed(path):
                        truncated = True
                        continue
                    try:
                        entry_info = entry.stat(follow_symlinks=False)
                        if entry.is_symlink() or _linked(entry_info):
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if depth < MAX_DEPTH:
                                pending.append((path, depth + 1, workspace, root))
                            else:
                                truncated = True
                            continue
                        if not entry.is_file(follow_symlinks=False) or not guard.allows(
                            path
                        ):
                            continue
                        if preview and not path.name.lower().endswith(_SUFFIXES[3][1]):
                            continue
                        info = _file_info(path, entry_info)
                        if info is None:
                            continue
                        online_only = is_cloud_offline(entry_info) or is_cloud_offline(
                            info
                        )
                        lowered_name = entry.name.lower()
                        content_sniffed = not online_only and lowered_name.endswith(
                            _SNIFFED_SUFFIXES
                        )
                        header_checked = False
                        try:
                            kind = _kind(path, allow_read=not online_only)
                            if (
                                not online_only
                                and kind == "RAW"
                                and may_be_header_template(path)
                                and 0 < info.st_size < HEADER_TEMPLATE_BYTES
                            ):
                                header_checked = True
                                if _header_only(path, info.st_size):
                                    if track_cache:
                                        if watched_non_genome < _MAX_WATCHED_NON_GENOME:
                                            watched_files[path] = file_cache_stamp(info)
                                            watched_non_genome += 1
                                            if (
                                                scan_start_ns - info.st_mtime_ns
                                                < _RACY_MTIME_NS
                                            ):
                                                racy_content_files.add(path)
                                        else:
                                            cacheable = False
                                    continue
                        except OSError as error:
                            if not dataless_read_refused(error):
                                raise
                            online_only = True
                            cacheable = False
                            kind = _kind(path, allow_read=False)
                        if kind is None:
                            if track_cache and content_sniffed:
                                if watched_non_genome < _MAX_WATCHED_NON_GENOME:
                                    watched_files[path] = file_cache_stamp(info)
                                    watched_non_genome += 1
                                    if (
                                        scan_start_ns - info.st_mtime_ns
                                        < _RACY_MTIME_NS
                                    ):
                                        racy_content_files.add(path)
                                else:
                                    cacheable = False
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
                        cacheable = False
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
                    if track_cache:
                        watched_files[path] = file_cache_stamp(info)
                        if (content_sniffed or header_checked) and (
                            scan_start_ns - info.st_mtime_ns < _RACY_MTIME_NS
                        ):
                            racy_content_files.add(path)
                    files += 1
        except OSError:
            truncated |= preview
            cacheable = False
            continue
        if dir_names is not None:
            if dir_truncated:
                cacheable = False
            else:
                racy_dir_names[folder] = frozenset(dir_names)
    for person in people.values():
        person["files"].sort(key=file_order)
    scan_truncated = truncated or bool(pending)
    if scan_truncated:
        cacheable = False
    return LibraryScan(
        people=list(people.values()),
        unassigned=unassigned,
        stamps=stamps,
        locations=locations,
        truncated=scan_truncated,
        person_folders=person_folders,
        workspaces=workspaces,
        watched_dirs=watched_dirs,
        watched_files=watched_files,
        racy_dir_names=racy_dir_names,
        racy_content_files=frozenset(racy_content_files),
        reference_roots_used=tuple(references) if track_cache else (),
        cacheable=cacheable,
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

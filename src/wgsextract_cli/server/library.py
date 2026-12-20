"""Shared file classification, stamp, and workspace fact helpers for library tools.

Full directory scanning lives exclusively in the Go daemon
(``daemon/internal/library/scanner.go``).
"""

import hashlib
import math
import os
import stat
import sys
import zlib
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Literal

from wgsextract_cli.core.alignment.metrics import DEPTH_SAMPLED
from wgsextract_cli.core.mygenomes.not_genomes import (
    HEADER_TEMPLATE_BYTES,
    header_only,
    may_be_header_template,
)
from wgsextract_cli.core.paths import (
    is_cloud_offline,
    is_reparse_link,
    stat_identity_time_ns,
)
from wgsextract_cli.core.quick_sex import SexEvidence, combine_sex
from wgsextract_cli.core.sample_state import WorkspaceState
from wgsextract_cli.core.sample_workspace import SampleWorkspace
from wgsextract_cli.core.sample_workspace_format import read_workspace
from wgsextract_cli.policy import load_default_policy

from .path_guard import PathGuard
from .transport import (
    CoverageSummary,
    LibraryFile,
    LibraryPerson,
    LibrarySex,
)

_LIBRARY_LIMITS = load_default_policy().limits.library
FileKind = Literal[
    "BAM", "CRAM", "VCF", "gVCF", "FASTQ", "RAW", "cFASTA", "hFASTA", "unknown"
]
MAX_WORKSPACE_BYTES = _LIBRARY_LIMITS.max_workspace_bytes
_SNIFFED_SUFFIXES = (".txt", ".csv", ".tsv", ".txt.gz", ".csv.gz", ".tsv.gz", ".zip")
_SUFFIXES: tuple[tuple[FileKind, tuple[str, ...]], ...] = (
    ("BAM", (".bam",)),
    ("CRAM", (".cram",)),
    ("gVCF", (".g.vcf", ".g.vcf.gz", ".g.vcf.bgz", ".gvcf", ".gvcf.gz", ".gvcf.bgz")),
    ("VCF", (".vcf", ".vcf.gz", ".vcf.bgz")),
    ("FASTQ", (".fastq", ".fq", ".fastq.gz", ".fq.gz", ".fastq.bgz", ".fq.bgz")),
    ("RAW", (".raw", ".raw.gz")),
    ("cFASTA", (".cfa", ".cfa.gz", ".cfa.bgz", ".bfa", ".bfa.gz", ".bfa.bgz")),
    ("hFASTA", (".hfna", ".hfna.gz", ".hfna.bgz")),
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


def _zip_text_head(head: bytes) -> bytes | None:
    """The start of a ZIP's first member when it is a .txt, .csv or .tsv,
    from the archive's first bytes alone (its local header and the data after
    it; the central directory at the end is never read)."""
    if len(head) < 30 or head[:4] != b"PK\x03\x04":
        return None
    method = int.from_bytes(head[8:10], "little")
    name_len = int.from_bytes(head[26:28], "little")
    extra_len = int.from_bytes(head[28:30], "little")
    member = head[30 : 30 + name_len].decode("utf-8", "replace").lower()
    if not member.endswith((".txt", ".csv", ".tsv")):
        return None
    data = head[30 + name_len + extra_len :]
    if method == 0:
        return data
    if method != 8:
        return None
    try:
        return zlib.decompressobj(-zlib.MAX_WBITS).decompress(data, 4096)
    except zlib.error:
        return None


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
        if name.startswith(
            ("genome_", "23andme", "ancestrydna", "myheritage", "ftdna", "livingdna")
        ):
            return "RAW"
        # A kit WGS Extract zipped: <base>_23andMe_V3.zip holds <base>_23andMe_V3.txt.
        member_head = _zip_text_head(read_head(path))
        if member_head is None:
            return None
        raw_head = member_head
    else:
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
        # FTDNA, MyHeritage, Genera and meuDNA label the genotype RESULT.
        if {b"rsid", b"chromosome", b"position"}.issubset(columns) and (
            b"genotype" in columns
            or b"result" in columns
            or {b"allele1", b"allele2"}.issubset(columns)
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


def _sex_evidence_supported(evidence: LibrarySex | None) -> bool:
    if evidence is None:
        return False
    return evidence["value"] in {"Male", "Female"} and (
        evidence["declared"] or evidence["confidence"] != "low"
    )


def apply_observed_sex(
    file: LibraryFile,
    observed: LibrarySex | None,
    *,
    overwrite_observed: bool = False,
) -> bool:
    """Attach verified observed sex to ``file`` without overriding a manual declaration."""
    if observed is None or not _sex_evidence_supported(observed):
        return False
    if not overwrite_observed and _sex_evidence_supported(file.get("observed_sex")):
        return False
    normalized: LibrarySex = {
        "value": observed["value"],
        "method": observed["method"],
        "confidence": observed["confidence"],
        "declared": False,
    }
    file["observed_sex"] = normalized
    existing = file.get("sex_evidence")
    if existing is None or not existing["declared"]:
        if overwrite_observed or not _sex_evidence_supported(existing):
            file["sex"] = normalized["value"]
            file["sex_evidence"] = LibrarySex(
                value=normalized["value"],
                method=normalized["method"],
                confidence=normalized["confidence"],
                declared=False,
            )
    return True


def summarize_person_sex(person: LibraryPerson) -> None:
    """Compute person-level sex evidence across ``person['files']``, matching Go's SummarizePersonSex."""
    facts = [
        SexEvidence(
            value=ev["value"],
            method=ev["method"],
            confidence=ev["confidence"],
            declared=ev["declared"],
        )
        for file in person["files"]
        if (ev := file.get("sex_evidence")) is not None
    ]
    combined = combine_sex(facts)
    person["sex_evidence"] = {
        "value": combined.value,
        "method": combined.method,
        "confidence": combined.confidence,
        "declared": combined.declared,
    }


def apply_coverage_enrichment(
    people: list[LibraryPerson],
    unassigned: list[LibraryFile],
    summaries: Mapping[str, CoverageSummary],
) -> None:
    """Attach verified whole-file coverage summaries and hydrate observed sex."""
    if not summaries:
        return

    def enrich(files: list[LibraryFile]) -> bool:
        sex_changed = False
        for file in files:
            summary = summaries.get(file["id"])
            if summary is None:
                continue
            file["coverage"] = summary
            if "mean_depth" in summary:
                file["depth"] = summary["mean_depth"]
            file["depth_estimated"] = summary.get("depth_method") == "sampled_windows"
            if apply_observed_sex(file, summary.get("sex_evidence")):
                sex_changed = True
        return sex_changed

    enrich(unassigned)
    for person in people:
        if enrich(person["files"]):
            summarize_person_sex(person)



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

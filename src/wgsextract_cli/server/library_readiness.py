"""Cheap, offline readiness facts, not a substitute for operation preflight."""

from functools import lru_cache
from pathlib import Path

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.alignment.cram_header import read_cram_header
from wgsextract_cli.core.artifact_facts import (
    assembly_of,
    header_lengths,
    index_paths,
    read_header,
)
from wgsextract_cli.core.bgzf import is_bgzf
from wgsextract_cli.core.ref_library.assets import sequence_signature
from wgsextract_cli.core.ref_library.catalog import get_available_genomes
from wgsextract_cli.core.utils import UsageError, WGSExtractError
from wgsextract_cli.core.vcf_headers import AssemblyEvidence

from .library import file_stamp
from .operations import PathGuard
from .preflight_readiness import alignment_sort_order
from .transport import LibraryFile, LibraryReadiness

_HEADER_LIMIT = 256 << 10
_ALIGNMENT_HEADER_LIMIT = (
    2 << 20
)  # Decoy-rich references can have thousands of @SQ lines.


def _catalog_reference(signature: str) -> str | None:
    matches: dict[str, str] = {}
    for row in get_available_genomes():
        if row.get("md5") == signature:
            matches.setdefault(row["final"], row["code"])
    return next(iter(matches.values())) if len(matches) == 1 else None


@lru_cache(maxsize=4096)
def _header_facts(
    path: Path, kind: str, _stamp: tuple[int, ...]
) -> tuple[str | None, bool | None, bool, str | None]:
    if kind == "vcf":
        try:
            indexable = is_bgzf(str(path))
        except WGSExtractError:
            return None, None, False, None
        header = read_header(path, kind, limit=_HEADER_LIMIT)
        if not header or not (
            header.startswith("##fileformat=VCF") and "\n#CHROM\t" in header
        ):
            return None, None, indexable, None
        try:
            build = AssemblyEvidence.from_vcf(header, "input").build
        except (UsageError, ValueError):
            build = None
        return build, None, indexable, None
    header = (
        read_cram_header(path, limit=_ALIGNMENT_HEADER_LIMIT)
        if kind == "cram"
        else read_header(path, kind, limit=_ALIGNMENT_HEADER_LIMIT)
    )
    if not header:
        return None, None, True, None
    order = alignment_sort_order(header)
    sorted_in_header = (
        True
        if order == "coordinate"
        else False
        if order in {"unsorted", "queryname"}
        else None
    )
    try:
        lengths = header_lengths(header)
        build = assembly_of(lengths)
        reference = _catalog_reference(sequence_signature(lengths)) if lengths else None
    except ValueError:
        build = None
        reference = None
    return build, sorted_in_header, True, reference


def add_readiness(
    file: LibraryFile, path: Path, stamp: tuple[int, ...], *scopes: PathGuard
) -> None:
    kind = file["kind"].lower()
    if kind == "gvcf":
        kind = "vcf"
    if kind not in {"bam", "cram", "vcf"}:
        return
    allowed = [scope for scope in scopes if scope.allows(path)]
    try:
        if not allowed or file_stamp(path.lstat()) != stamp:
            return
        build, coordinate_sorted, indexable, reference = _header_facts(
            path, kind, stamp
        )
        readiness = LibraryReadiness()
        if indexable:
            with read_scope.limited_to(
                lambda p: any(scope.allows(p) for scope in allowed)
            ):
                readiness["index"] = "present" if index_paths(path, kind) else "missing"
        if coordinate_sorted is not None:
            readiness["coordinate_sorted"] = coordinate_sorted
        if readiness:
            file["readiness"] = readiness
        if build is not None:
            file.setdefault("build", build)
        if reference is not None:
            file["ref"] = reference
    except OSError:
        return

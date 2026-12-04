"""Cheap, offline readiness facts, not a substitute for operation preflight."""

import stat
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Literal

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
from wgsextract_cli.core.ref_library.catalog import (
    get_available_genomes,
    get_genome_status,
)
from wgsextract_cli.core.ref_library.models import identify_reference
from wgsextract_cli.core.ref_library.remote_sizes import CACHE_FILE, cached_sizes
from wgsextract_cli.core.utils import UsageError, WGSExtractError
from wgsextract_cli.core.vcf_headers import AssemblyEvidence

from .library import file_stamp
from .operations import PathGuard
from .preflight_readiness import alignment_sort_order
from .transport import LibraryFile, LibraryReadiness

_HEADER_LIMIT = 2 << 20
ReferenceStatus = Literal["installed", "unindexed", "incomplete", "missing"]
_REFERENCE_STATES: tuple[ReferenceStatus, ...] = (
    "installed",
    "unindexed",
    "incomplete",
    "missing",
)


@lru_cache(maxsize=256)
def _catalog_model(signature: str) -> tuple[str, str, str] | None:
    for genome in get_available_genomes():
        if genome["md5"] == signature and genome["code"] and genome["final"]:
            return str(genome["code"]), str(genome["final"]), str(genome["url"] or "")
    return None


def catalog_sizes(root: str | None, scope: PathGuard) -> dict[str, int]:
    if not root:
        return {}
    cache = Path(root) / CACHE_FILE
    try:
        if scope.allows(cache) and stat.S_ISREG(cache.lstat().st_mode):
            return cached_sizes(Path(root), limit=256 << 10)
    except OSError:
        pass
    return {}


@lru_cache(maxsize=4096)
def _header_facts(
    path: Path, kind: str, _stamp: tuple[int, ...]
) -> tuple[str | None, bool | None, bool, str | None, tuple[str, str, str] | None]:
    indexable = True
    if kind == "vcf":
        try:
            indexable = is_bgzf(str(path))
        except WGSExtractError:
            return None, None, False, None, None
        header = read_header(path, kind, limit=_HEADER_LIMIT)
        if not header or not (
            header.startswith("##fileformat=VCF") and "\n#CHROM\t" in header
        ):
            return None, None, indexable, None, None
        try:
            build = AssemblyEvidence.from_vcf(header, "input").build
        except (UsageError, ValueError):
            build = None
        try:
            catalog = _catalog_model(sequence_signature(header_lengths(header)))
        except ValueError:
            catalog = None
        return build, None, indexable, catalog[0] if catalog else None, None
    header = (
        read_cram_header(path, limit=_HEADER_LIMIT)
        if kind == "cram"
        else read_header(path, kind, limit=_HEADER_LIMIT)
    )
    if not header:
        return None, None, True, None, None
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
        signature = sequence_signature(lengths)
        catalog = _catalog_model(signature)
        model = identify_reference(header, signature)
        reference = (
            catalog[0]
            if catalog
            else model.name
            if model and model.evidence == "signature"
            else None
        )
    except ValueError:
        build = reference = None
        catalog = None
    return build, sorted_in_header, True, reference, catalog


def add_readiness(
    file: LibraryFile,
    path: Path,
    stamp: tuple[int, ...],
    *scopes: PathGuard,
    ref_root: str | None = None,
    sizes: Mapping[str, int] | None = None,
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
        build, coordinate_sorted, indexable, reference, catalog = _header_facts(
            path, kind, stamp
        )
        readiness = LibraryReadiness()
        if indexable:
            with read_scope.limited_to(
                lambda p: any(scope.allows(p) for scope in allowed)
            ):
                readiness["index"] = "present" if index_paths(path, kind) else "missing"
        if reference is not None:
            file["reference"] = reference
        if catalog and ref_root:
            with read_scope.limited_to(
                lambda p: any(scope.allows(p) for scope in scopes)
            ):
                status = get_genome_status(catalog[1], ref_root, require_gzi=True)
            for value in _REFERENCE_STATES:
                if status == value:
                    readiness["catalog_reference"] = value
                    break
            if sizes and (size := sizes.get(catalog[2])) and size <= 2**53 - 1:
                readiness["reference_download_bytes"] = size
        if coordinate_sorted is not None:
            readiness["coordinate_sorted"] = coordinate_sorted
        if readiness:
            file["readiness"] = readiness
        if build is not None:
            file.setdefault("build", build)
    except OSError:
        return

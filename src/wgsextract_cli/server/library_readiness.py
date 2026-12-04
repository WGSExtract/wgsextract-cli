"""Cheap, offline readiness facts, not a substitute for operation preflight."""

import stat
from collections.abc import Mapping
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
from wgsextract_cli.core.ref_library.models import identify_reference
from wgsextract_cli.core.ref_library.remote_sizes import CACHE_FILE, cached_sizes
from wgsextract_cli.core.utils import UsageError, WGSExtractError
from wgsextract_cli.core.vcf_headers import AssemblyEvidence

from .library import file_stamp
from .library_catalog import CatalogMatch, catalog_readiness, match_catalog
from .operations import PathGuard
from .preflight_readiness import alignment_sort_order
from .transport import LibraryFile, LibraryReadiness

_HEADER_LIMIT = 256 << 10
_ALIGNMENT_HEADER_LIMIT = (
    2 << 20
)  # Decoy-rich references can have thousands of @SQ lines.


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
) -> tuple[str | None, bool | None, bool, str | None, CatalogMatch | None]:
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
            catalog = match_catalog(sequence_signature(header_lengths(header)), header)
        except ValueError:
            catalog = None
        reference = catalog.named.code if catalog and catalog.named else None
        return build, None, indexable, reference, None
    header = (
        read_cram_header(path, limit=_ALIGNMENT_HEADER_LIMIT)
        if kind == "cram"
        else read_header(path, kind, limit=_ALIGNMENT_HEADER_LIMIT)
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
        catalog = match_catalog(signature, header)
        if catalog:
            reference = catalog.named.code if catalog.named else None
        else:
            model = identify_reference(header, signature)
            reference = model.name if model and model.evidence == "signature" else None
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
        if catalog and ref_root:
            with read_scope.limited_to(
                lambda p: any(scope.allows(p) for scope in scopes)
            ):
                reference, catalog_facts = catalog_readiness(catalog, ref_root, sizes)
            readiness.update(catalog_facts)
        if reference is not None:
            file["ref"] = reference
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

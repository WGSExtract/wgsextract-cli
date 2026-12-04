"""Cheap, offline readiness facts, not a substitute for operation preflight."""

import re
import stat
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.alignment.cram_header import read_cram_header
from wgsextract_cli.core.artifact_facts import (
    assembly_of,
    header_lengths,
    index_paths,
    read_header,
)
from wgsextract_cli.core.bgzf import is_bgzf
from wgsextract_cli.core.microarray.revisions import raw_header_identity
from wgsextract_cli.core.ref_library.assets import sequence_signature
from wgsextract_cli.core.ref_library.models import identify_reference
from wgsextract_cli.core.ref_library.remote_sizes import CACHE_FILE, cached_sizes
from wgsextract_cli.core.utils import UsageError, WGSExtractError
from wgsextract_cli.core.variant_confidence_header import detect_caller
from wgsextract_cli.core.variant_integrity import (
    unverified_variant_end,
    variant_end_stamp,
)
from wgsextract_cli.core.vcf_headers import AssemblyEvidence

from .index_access import index_access_problem
from .library import file_stamp
from .library_catalog import CatalogMatch, catalog_readiness, match_catalog
from .library_variant_facts import VariantVerdicts
from .library_variant_sources import VariantHeader, variant_header
from .operations import PathGuard
from .preflight_readiness import alignment_sort_order
from .transport import LibraryFile, LibraryReadiness

_HEADER_LIMIT = 256 << 10
_ALIGNMENT_HEADER_LIMIT = (
    2 << 20
)  # Decoy-rich references can have thousands of @SQ lines.
_CALLER_NAMES = {
    "deepvariant": "DeepVariant",
    "mutect2": "Mutect2",
    "dragen": "DRAGEN",
    "clair3": "Clair3",
    "gatk": "GATK",
    "freebayes": "FreeBayes",
    "strelka": "Strelka",
    "bcftools": "bcftools",
}


class HeaderFacts(NamedTuple):
    build: str | None = None
    sorted: bool | None = None
    indexable: bool = True
    reference: str | None = None
    catalog: CatalogMatch | None = None
    caller: str | None = None
    kit: str | None = None
    variant: VariantHeader | None = None
    index_blocker: str | None = None


def _caller(header: str) -> str | None:
    caller = detect_caller(header.splitlines())
    if caller == "unknown" and re.search(
        r'^##source="?DeepVariant(?=["\s-]|$)', header, re.I | re.M
    ):
        caller = "deepvariant"
    if caller == "deepvariant" and (
        version := re.search(
            r'^##DeepVariant_version="?v?([0-9]{1,4}(?:\.[0-9]{1,4}){0,3})"?\s*$',
            header,
            re.I | re.M,
        )
    ):
        return f"DeepVariant {version[1]}"
    return _CALLER_NAMES.get(caller)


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
def _header_facts(path: Path, kind: str, _stamp: tuple[int, ...]) -> HeaderFacts:
    if kind == "raw":
        if not (header := read_header(path, kind, limit=_HEADER_LIMIT)):
            return HeaderFacts(indexable=False)
        vendor, chip, build = raw_header_identity(header)
        kit = f"{vendor} {chip}" if vendor and chip and len(chip) <= 32 else vendor
        return HeaderFacts(build=build, indexable=False, kit=kit)
    if kind == "vcf":
        try:
            indexable = is_bgzf(str(path))
        except WGSExtractError:
            return HeaderFacts(indexable=False)
        header = read_header(path, kind, limit=_HEADER_LIMIT)
        if not header or not (
            header.startswith("##fileformat=VCF") and "\n#CHROM\t" in header
        ):
            return HeaderFacts(
                indexable=indexable,
                index_blocker="The Library couldn't verify this VCF's header.",
            )
        try:
            build = AssemblyEvidence.from_vcf(header, "input").build
        except (UsageError, ValueError):
            build = None
        try:
            catalog = match_catalog(sequence_signature(header_lengths(header)), header)
        except ValueError:
            catalog = None
        reference = catalog.named.code if catalog and catalog.named else None
        return HeaderFacts(
            build=build,
            indexable=indexable,
            reference=reference,
            caller=_caller(header),
            variant=variant_header(header),
        )
    header = (
        read_cram_header(path, limit=_ALIGNMENT_HEADER_LIMIT)
        if kind == "cram"
        else read_header(path, kind, limit=_ALIGNMENT_HEADER_LIMIT)
    )
    if not header:
        return HeaderFacts()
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
    return HeaderFacts(build, sorted_in_header, True, reference, catalog)


def add_readiness(
    file: LibraryFile,
    path: Path,
    stamp: tuple[int, ...],
    guard: PathGuard,
    browse_scope: PathGuard,
    *,
    variant_verdicts: VariantVerdicts,
    ref_root: str | None = None,
    sizes: Mapping[str, int] | None = None,
) -> VariantHeader | None:
    kind = file["kind"].lower()
    if kind == "gvcf":
        kind = "vcf"
    if kind not in {"bam", "cram", "vcf", "raw"}:
        return None
    scopes = (guard, browse_scope)
    allowed = [scope for scope in scopes if scope.allows(path)]
    try:
        if not allowed or file_stamp(path.lstat()) != stamp:
            return None
        facts = _header_facts(path, kind, stamp)
        reference = facts.reference
        readiness = LibraryReadiness()
        if facts.indexable:
            with read_scope.limited_to(
                lambda p: any(scope.allows(p) for scope in allowed)
            ):
                readiness["index"] = "present" if index_paths(path, kind) else "missing"
            if readiness["index"] == "missing" and (
                blocker := index_access_problem(path, kind, guard)
            ):
                readiness["index_blocker"] = blocker
        if (
            kind == "vcf"
            and facts.indexable
            and variant_end_stamp(path, known_bgzf=True) == stamp
        ):
            cached = variant_verdicts.get(path, stamp)
            readiness["variant_problem"] = (cached or unverified_variant_end()).message
            if cached is None:
                readiness["variant_check_pending"] = True
            file["status"] = "needs_fix"
        elif facts.index_blocker:
            readiness.setdefault("index_blocker", facts.index_blocker)
        elif kind == "vcf" and not facts.indexable:
            readiness["index_blocker"] = (
                "This VCF isn't BGZF. Make a separate BGZF copy before indexing it."
            )
        if facts.catalog and ref_root:
            with read_scope.limited_to(
                lambda p: any(scope.allows(p) for scope in scopes)
            ):
                reference, catalog_facts = catalog_readiness(
                    facts.catalog, ref_root, sizes
                )
            readiness.update(catalog_facts)
        if reference is not None:
            file["ref"] = reference
        if facts.sorted is not None:
            readiness["coordinate_sorted"] = facts.sorted
        if readiness:
            file["readiness"] = readiness
        if facts.build is not None:
            file.setdefault("build", facts.build)
        if facts.caller is not None:
            file["caller"] = facts.caller
        if facts.kit is not None:
            file["kit"] = facts.kit
        return facts.variant
    except OSError:
        return None

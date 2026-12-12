"""Cheap, offline readiness facts, not a substitute for operation preflight."""

import os
import re
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.alignment.cram_header import read_cram_header
from wgsextract_cli.core.artifact_facts import (
    assembly_of,
    candidate_index_paths,
    header_lengths,
    index_paths,
    read_header,
)
from wgsextract_cli.core.bgzf import is_bgzf
from wgsextract_cli.core.microarray.revisions import raw_header_identity
from wgsextract_cli.core.paths import dataless_read_refused, is_cloud_offline
from wgsextract_cli.core.ref_library.assets import sequence_signature
from wgsextract_cli.core.ref_library.models import identify_reference
from wgsextract_cli.core.utils import UsageError, WGSExtractError
from wgsextract_cli.core.variant_confidence_header import detect_caller
from wgsextract_cli.core.variant_integrity import (
    unverified_variant_end,
    variant_end_stamp,
)
from wgsextract_cli.core.vcf_headers import AssemblyEvidence
from wgsextract_cli.core.vcf_repair import (
    COPY_SUFFIXES,
    GZIP_CHECK_DEFERRED,
    SORT_SUFFIXES,
    UNSORTED_VCF,
    copy_companions,
    copy_conflict,
    copy_destination,
    gzip_copy_problem,
    probe_vcf_header,
    sort_conflict,
    sort_destination,
    vcf_order_problem,
)

from .index_access import index_access_problem
from .library import WatchedFiles, file_stamp, watch_file
from .library_catalog import (
    CatalogMatch,
    catalog_readiness,
    catalog_repair,
    match_catalog,
)
from .library_variant_facts import VariantVerdicts
from .library_variant_sources import VariantHeader, variant_header
from .operations import PathGuard
from .preflight_readiness import alignment_sort_order
from .repair_hints import (
    alignment_indexable,
    bgzf_hint,
    index_hint,
    sort_hint,
    vcf_sort_hint,
)
from .transport import LibraryFile, LibraryReadiness, RepairHint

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
    variant_problem: str | None = None
    plain_vcf: bool = False
    has_contigs: bool = False
    unaligned: bool = False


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


@lru_cache(maxsize=4096)
def _header_facts(path: Path, kind: str, _stamp: tuple[int, ...]) -> HeaderFacts:
    if kind == "raw":
        if not (header := read_header(path, kind, limit=_HEADER_LIMIT)):
            return HeaderFacts(indexable=False)
        vendor, chip, build = raw_header_identity(header)
        kit = f"{vendor} {chip}" if vendor and chip and len(chip) <= 32 else vendor
        return HeaderFacts(build=build, indexable=False, kit=kit)
    if kind == "dfasta":
        from wgsextract_cli.core.raw._io import peek_dfna_header
        from wgsextract_cli.core.raw.reader import infer_dfasta_build

        header_obj = peek_dfna_header(path)
        meta = header_obj.modifiers if header_obj is not None else {}
        dfna_lengths: dict[str, int] | None = None
        if header_obj is not None and (raw_ln := meta.get("LN")):
            try:
                dfna_lengths = {header_obj.name: int(raw_ln)}
            except ValueError:
                dfna_lengths = None
        build = infer_dfasta_build(meta, dfna_lengths)
        reference = meta.get("reference", "").strip() or None
        raw_caller = meta.get("caller", "").strip()
        caller = (
            _CALLER_NAMES.get(raw_caller.lower(), raw_caller) if raw_caller else None
        )
        compressed = path.name.lower().endswith((".gz", ".bgz"))
        try:
            indexable = is_bgzf(str(path)) if compressed else True
        except WGSExtractError as error:
            if (cause := error.__cause__) is not None and dataless_read_refused(cause):
                raise cause from None
            indexable = False
        return HeaderFacts(
            build=build,
            indexable=indexable,
            reference=reference,
            caller=caller,
        )
    if kind == "vcf":
        probe = probe_vcf_header(path)
        if probe.problem or not (header := probe.text):
            return HeaderFacts(indexable=False, variant_problem=probe.problem)
        try:
            indexable = is_bgzf(str(path))
        except WGSExtractError as error:
            if (cause := error.__cause__) is not None and dataless_read_refused(cause):
                raise cause from None
            return HeaderFacts(
                indexable=False,
                variant_problem="The VCF compression header could not be read.",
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
            plain_vcf=probe.plain,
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
        lengths = {}
    return HeaderFacts(
        build,
        sorted_in_header,
        True,
        reference,
        catalog,
        has_contigs=bool(lengths),
        unaligned=not lengths,
    )


def _apply_vcf_sort_readiness(
    readiness: LibraryReadiness,
    path: Path,
    guard: PathGuard,
    watched_files: WatchedFiles | None = None,
) -> bool:
    """Record unsorted VCF readiness; return True when only manual sort applies."""
    readiness["coordinate_sorted"] = False
    if path.name.lower().endswith(SORT_SUFFIXES):
        destination = sort_destination(path)
        if not guard.allows(path.parent):
            readiness["index_blocker"] = UNSORTED_VCF
            return True
        if not all(
            guard.allows(item) for item in (destination, *copy_companions(destination))
        ):
            readiness["index_blocker"] = (
                "The sorted copy's location isn't allowed for writes by this app."
            )
        else:
            if watched_files is not None:
                for item in (destination, *copy_companions(destination)):
                    watch_file(watched_files, item)
            if conflict := sort_conflict(destination):
                readiness["index_blocker"] = conflict
            elif not os.access(destination.parent, os.W_OK):
                readiness["index_blocker"] = "The file's folder isn't writable."
            else:
                readiness.pop("index_blocker", None)
                readiness["quick_sort"] = True
        return False
    readiness["index_blocker"] = UNSORTED_VCF
    return True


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
    watched_files: WatchedFiles | None = None,
) -> VariantHeader | None:
    if file.get("status") == "online_only":
        return None
    kind = file["kind"].lower()
    if kind == "gvcf":
        kind = "vcf"
    if kind not in {"bam", "cram", "vcf", "raw", "fastq", "dfasta"}:
        return None
    scopes = (guard, browse_scope)
    allowed = [scope for scope in scopes if scope.allows(path)]
    try:
        info = path.lstat()
        if is_cloud_offline(info):
            file["status"] = "online_only"
            return None
        if not allowed or file_stamp(info) != stamp:
            return None
        # Explicit origin ("generated" vs "lab") governs validation; fall back to
        # subfolder location only when no explicit origin is recorded.
        origin = file.get("origin")
        is_generated = origin == "generated" or (
            origin is None and bool(file.get("folder"))
        )
        if kind == "fastq":
            if is_generated:
                return None
            with path.open("rb") as stream:
                magic = stream.read(2)
            if magic != b"\x1f\x8b":
                file["readiness"] = LibraryReadiness(fastq_uncompressed=True)
                file["status"] = "needs_fix"
            return None
        facts = _header_facts(path, kind, stamp)
        reference = facts.reference
        readiness = LibraryReadiness()
        is_unaligned = facts.unaligned
        bgzf_copy = False
        vcf_sort_copy = False
        gzip_problem = None
        if facts.indexable and not is_unaligned:
            if watched_files is not None:
                for candidate in candidate_index_paths(path, kind):
                    if any(scope.allows(candidate) for scope in allowed):
                        watch_file(watched_files, candidate)
            with read_scope.limited_to(
                lambda p: any(scope.allows(p) for scope in allowed)
            ):
                found_indexes = index_paths(path, kind)
            if not found_indexes:
                readiness["index"] = "missing"
            elif kind == "dfasta" and path.name.lower().endswith((".gz", ".bgz")):
                gzi = Path(f"{path}.gzi")
                with read_scope.limited_to(
                    lambda p: any(scope.allows(p) for scope in allowed)
                ):
                    gzi_ok = read_scope.may_follow(gzi) and gzi.is_file()
                if not gzi_ok:
                    readiness["index"] = "missing"
                else:
                    try:
                        fai_mtime = Path(found_indexes[0]).lstat().st_mtime_ns
                        gzi_mtime = gzi.lstat().st_mtime_ns
                        stale = min(fai_mtime, gzi_mtime) < info.st_mtime_ns
                    except OSError:
                        stale = True
                    readiness["index"] = "stale" if stale else "present"
            else:
                stale = True
                for idx in found_indexes:
                    try:
                        if Path(idx).lstat().st_mtime_ns >= info.st_mtime_ns:
                            stale = False
                            break
                    except OSError:
                        continue
                readiness["index"] = "stale" if stale else "present"
            if (
                not is_generated
                and readiness["index"] in {"missing", "stale"}
                and (blocker := index_access_problem(path, kind, guard))
            ):
                readiness["index_blocker"] = blocker
        if is_generated or is_unaligned:
            pass
        elif facts.variant_problem:
            readiness["variant_problem"] = facts.variant_problem
            file["status"] = "needs_fix"
        elif (
            kind == "vcf"
            and facts.indexable
            and variant_end_stamp(path, known_bgzf=True) == stamp
        ):
            cached = variant_verdicts.get(path, stamp)
            readiness["variant_problem"] = (cached or unverified_variant_end()).message
            if cached is None:
                readiness["variant_check_pending"] = True
            file["status"] = "needs_fix"
        elif (
            kind == "vcf"
            and facts.indexable
            and readiness.get("index") in {"missing", "stale"}
        ):
            order_problem = vcf_order_problem(path, stamp, compressed=True)
            if order_problem == UNSORTED_VCF:
                vcf_sort_copy = _apply_vcf_sort_readiness(
                    readiness, path, guard, watched_files
                )
            elif order_problem:
                readiness["index_blocker"] = order_problem
        elif kind == "vcf" and not facts.indexable:
            gzip_problem = None if facts.plain_vcf else gzip_copy_problem(path, stamp)
            named_copy = path.name.lower().endswith(COPY_SUFFIXES)
            if facts.plain_vcf and path.name.lower().endswith(".vcf"):
                readiness["plain_vcf"] = True
            order_problem = (
                vcf_order_problem(path, stamp, compressed=not facts.plain_vcf)
                if gzip_problem is None
                else None
            )
            if order_problem == UNSORTED_VCF:
                vcf_sort_copy = _apply_vcf_sort_readiness(
                    readiness, path, guard, watched_files
                )
            elif order_problem:
                readiness["index_blocker"] = order_problem
            elif named_copy and (
                gzip_problem is None or gzip_problem == GZIP_CHECK_DEFERRED
            ):
                destination = copy_destination(path)
                if not guard.allows(path.parent):
                    bgzf_copy = True
                    readiness["index_blocker"] = (
                        "This VCF isn't BGZF. Make a separate BGZF copy before indexing it."
                    )
                elif not all(
                    guard.allows(item)
                    for item in (destination, *copy_companions(destination))
                ):
                    readiness["index_blocker"] = (
                        "The compressed copy's location isn't allowed for writes by this app."
                    )
                else:
                    if watched_files is not None:
                        for item in (destination, *copy_companions(destination)):
                            watch_file(watched_files, item)
                    if problem := copy_conflict(destination):
                        readiness["index_blocker"] = problem
                    elif not os.access(destination.parent, os.W_OK):
                        readiness["index_blocker"] = "The file's folder isn't writable."
                    else:
                        readiness["quick_compress"] = True
            elif gzip_problem is None:
                bgzf_copy = True
                readiness["index_blocker"] = (
                    "This VCF isn't BGZF. Make a separate BGZF copy before indexing it."
                )
            elif gzip_problem.code == "variant_truncated":
                readiness["variant_problem"] = gzip_problem.message
                file["status"] = "needs_fix"
            else:
                readiness["index_blocker"] = gzip_problem.message
        if facts.catalog and ref_root:
            with read_scope.limited_to(
                lambda p: any(scope.allows(p) for scope in scopes)
            ):
                reference, catalog_facts = catalog_readiness(
                    facts.catalog, ref_root, sizes, watched_files=watched_files
                )
            readiness.update(catalog_facts)
        if reference is not None:
            file["ref"] = reference
        if facts.sorted is not None and not is_unaligned:
            readiness["coordinate_sorted"] = facts.sorted
        # Summary Library reads intentionally omit the absolute file location.
        if (
            "location" in file
            and not is_generated
            and not is_unaligned
            and guard.allows(path)
        ):
            repairs: list[RepairHint] = []
            if not readiness.get("variant_problem"):
                if (
                    facts.sorted is False
                    and facts.has_contigs
                    and alignment_indexable(path, kind)
                ):
                    repairs.append(sort_hint(path))
                elif readiness.get("quick_sort"):
                    repairs.append(vcf_sort_hint(path, quick=True))
                elif vcf_sort_copy:
                    repairs.append(vcf_sort_hint(path))
                elif readiness.get("quick_compress"):
                    repairs.append(bgzf_hint(path, quick=True))
                elif bgzf_copy:
                    repairs.append(bgzf_hint(path))
                elif (
                    readiness.get("index") in {"missing", "stale"}
                    and (kind == "vcf" or facts.sorted is True)
                    and readiness.get("coordinate_sorted") is not False
                    and (index := index_hint(path, kind, guard))
                ):
                    repairs.append(index)
            if (
                facts.catalog
                and ref_root
                and readiness.get("catalog_reference") == "unindexed"
            ):
                if reference_fix := catalog_repair(
                    path, facts.catalog, ref_root, guard, reference, readiness
                ):
                    repairs.append(reference_fix)
            if repairs:
                readiness["repairs"] = repairs
        if readiness:
            file["readiness"] = readiness
        if facts.build is not None:
            file.setdefault("build", facts.build)
        if facts.caller is not None:
            file["caller"] = facts.caller
        if facts.kit is not None:
            file["kit"] = facts.kit
        return facts.variant
    except OSError as error:
        if dataless_read_refused(error):
            file["status"] = "online_only"
        return None

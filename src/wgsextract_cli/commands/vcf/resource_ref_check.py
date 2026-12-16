"""Annotation input checks against the reference FASTA and query build."""

import gzip
import re
import zlib
from collections.abc import Mapping, Sequence
from functools import cache
from pathlib import Path

from wgsextract_cli.core.alignment.metadata import (
    vcf_detection_header,
    vcf_metadata_build_hint,
)
from wgsextract_cli.core.bgzf import is_bgzf
from wgsextract_cli.core.builds import (
    build_from_chr1_length,
    build_from_path,
    canonical_build,
    display_build,
)
from wgsextract_cli.core.chromosomes import MITOCHONDRIAL_ALIASES, chromosome_name
from wgsextract_cli.core.cytobands import CHROMOSOME_LENGTHS
from wgsextract_cli.core.methylation_annotations import (
    chromosomes as methylation_chromosomes,
)
from wgsextract_cli.core.ref_library.resolver import header_contig_lengths
from wgsextract_cli.core.result_warnings import (
    RESOURCE_REF_MISMATCH_EXCLUDED,
    ResultWarning,
)
from wgsextract_cli.core.results import warn
from wgsextract_cli.core.utils import UsageError, WGSExtractError, run_command
from wgsextract_cli.core.variant_files import is_vcf_path, match_chromosome_name

_PRIMARY_CONTIG_ORDER = (*(f"chr{i}" for i in range(1, 23)), "chrX", "chrY")
_GNOMAD_V4_RE = re.compile(r"\bgnomad\s+v?4(?:\.\d+)?\b", re.IGNORECASE)
_GNOMAD_V2_RE = re.compile(r"\bgnomad\s+v?2(?:\.\d+)?\b", re.IGNORECASE)
_BUILD_COLUMN_NAMES = frozenset({"genome", "build", "assembly"})

# Fewer checked resource records can't tell a stale row or two from a wrong build.
_WRONG_BUILD_MIN_RECORDS = 20
# An allele table's build check reads this many rows from blocks spread
# through the file: its first rows can't tell, as hg19 and hg38 share some
# leading coordinates (chr1's first gene, OR4F5, has the same in both).
_BUILD_SAMPLE_ROWS = 1000
_BUILD_SAMPLE_BLOCKS = 64
# Every block htslib and bgzip write starts with this gzip header.
_BGZF_HEADER = b"\x1f\x8b\x08\x04\x00\x00\x00\x00\x00\xff\x06\x00BC\x02\x00"


def reference_lengths(reference: str) -> dict[str, int]:
    fai = Path(reference + ".fai")
    if not fai.is_file():
        raise WGSExtractError(
            f"Reference FASTA index missing: {fai}; run samtools faidx."
        )
    return {
        f[0]: int(f[1])
        for line in fai.read_text(encoding="utf-8").splitlines()
        if (f := line.split("\t"))
    }


def check_contig_lengths(
    header: str, lengths: dict[str, int], *, is_resource: bool
) -> set[str]:
    incompatible_mito = set()
    for contig, length in header_contig_lengths(header).items():
        alias = match_chromosome_name(contig, lengths)
        expected = lengths.get(alias or "")
        if expected is not None and expected != length:
            if (
                is_resource
                and alias in MITOCHONDRIAL_ALIASES
                and {length, expected} == {16569, 16571}
            ):
                incompatible_mito.add(contig)
                continue
            raise WGSExtractError(
                f"Reference/build mismatch: {contig} has length {length}, FASTA has {expected}."
            )
    return incompatible_mito


def warn_skipped_contigs(skipped: set[str], count: int) -> None:
    if skipped:
        warn(
            "annotation_contigs_not_in_reference",
            f"Excluded {count} resource records on contigs absent from the reference FASTA; these cannot be matched. No sample records were excluded.",
            count=count,
            contigs=",".join(sorted(skipped)),
        )


def record_count(vcf: str | Path) -> int:
    with gzip.open(vcf, "rb") as records:
        return sum(1 for line in records if not line.startswith(b"#"))


def _spread_lines(path: str) -> list[str]:
    """Complete lines from BGZF blocks spread evenly through ``path``, without
    reading the rest of it."""
    size = Path(path).stat().st_size
    blocks: dict[int, list[str]] = {}
    with open(path, "rb") as stream:
        for i in range(_BUILD_SAMPLE_BLOCKS):
            offset = size * i // _BUILD_SAMPLE_BLOCKS
            stream.seek(offset)
            data = stream.read(1 << 17)  # a block (<= 64 KiB) starts in the first half
            start = data.find(_BGZF_HEADER)
            while start != -1 and offset + start not in blocks:
                try:
                    text = zlib.decompressobj(31).decompress(data[start:])
                except zlib.error:  # header-like bytes inside compressed data
                    start = data.find(_BGZF_HEADER, start + 1)
                    continue
                lines = text.decode(errors="replace").split("\n")
                # A block starts and ends mid-line, except the file's first.
                blocks[offset + start] = lines[0 if offset + start == 0 else 1 : -1]
    per_block = _BUILD_SAMPLE_ROWS // max(len(blocks), 1)
    return [line for lines in blocks.values() for line in lines[:per_block]]


def _refuse_wrong_build(differ: int, checked: int, resource: str) -> None:
    if checked >= _WRONG_BUILD_MIN_RECORDS and differ * 2 > checked:
        raise WGSExtractError(
            f"Reference/build mismatch: {differ} of {checked} records in {resource} "
            "have a REF base that differs from the reference FASTA; the resource "
            "is likely for another genome build."
        )


def check_table_build(
    source: str, fields: list[str], lengths: dict[str, int], reference: str, work: str
) -> None:
    """Refuse an allele table for another build. Only its rows at the query's
    SNVs are normalized, too few for a small query to show the build, and a
    table has no contig lengths to compare; so check rows from across it."""
    chrom, pos, ref, alt = (fields.index(c) for c in ("CHROM", "POS", "REF", "ALT"))
    names: dict[str, str | None] = {}
    sites, beyond = [], 0
    for line in _spread_lines(source):
        row = line.rstrip("\r").split("\t")
        if line.startswith("#") or len(row) < len(fields):
            continue
        if row[chrom] not in names:
            names[row[chrom]] = match_chromosome_name(row[chrom], lengths)
        name = names[row[chrom]]
        if (
            not name
            or name in MITOCHONDRIAL_ALIASES  # hg19's chrM is another sequence
            or not row[pos].isdigit()
            or len(row[ref]) != 1
            or len(row[alt]) != 1
            or not {row[ref], row[alt]} <= set("ACGT")
        ):
            continue
        if int(row[pos]) > lengths[name]:
            beyond += 1
        else:
            sites.append(f"{name}\t{row[pos]}\t.\t{row[ref]}\t{row[alt]}\t.\t.\t.\n")
    if len(sites) + beyond < _WRONG_BUILD_MIN_RECORDS:
        return
    sample, kept = Path(work, "build-sample.vcf"), Path(work, "build-sample.vcf.gz")
    with sample.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write("##fileformat=VCFv4.2\n")
        handle.writelines(f"##contig=<ID={c},length={n}>\n" for c, n in lengths.items())
        handle.write("#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")
        handle.writelines(sites)
    run_command(
        ["bcftools", "norm", "-f", reference, "-c", "x", "-Oz", "-o", str(kept),
         str(sample)],
        capture_output=True,
    )  # fmt: skip
    checked = len(sites) + beyond
    _refuse_wrong_build(checked - record_count(kept), checked, Path(source).name)


def ref_mismatch_warning(
    removed: int, total: int, resource: str
) -> ResultWarning | None:
    """Describe resource records ``bcftools norm -c x`` dropped for a REF
    that differs from the FASTA; refuse a resource that mostly differs, as it
    is for another build and its chance matches would annotate wrong variants."""
    path = Path(resource)
    _refuse_wrong_build(removed, total, path.name)
    if not removed:
        return None
    return ResultWarning(
        RESOURCE_REF_MISMATCH_EXCLUDED,
        f"Excluded {removed} of {total} records in {path.name} whose REF base "
        "differs from the reference FASTA (e.g. hg19 bases left in a GRCh38 "
        "table); they annotate no variant. No sample records were excluded.",
        {
            "count": removed,
            "total": total,
            "resource": path.name,
            "resource_path": str(path.resolve()),
        },
    )


@cache
def _known_primary_lengths() -> dict[str, dict[int, str | None]]:
    """Map canonical primary contig name -> {length: unique canonical_build}."""
    by_chrom: dict[str, dict[int, str | None]] = {c: {} for c in _PRIMARY_CONTIG_ORDER}
    for build in ("hg19", "hg38"):
        for chrom, length in zip(
            _PRIMARY_CONTIG_ORDER, CHROMOSOME_LENGTHS[build], strict=True
        ):
            existing = by_chrom[chrom].get(length)
            by_chrom[chrom][length] = (
                build if existing is None or existing == build else None
            )
    for chrom_info in methylation_chromosomes("t2t"):
        if chrom_info.name in by_chrom:
            existing = by_chrom[chrom_info.name].get(chrom_info.length)
            by_chrom[chrom_info.name][chrom_info.length] = (
                "t2t" if existing is None or existing == "t2t" else None
            )
    return by_chrom


def _primary_build_from_lengths(lengths: Mapping[str, int]) -> str | None:
    """Identify the human assembly from primary chromosome lengths."""
    if not lengths:
        return None
    if chr1 := build_from_chr1_length(dict(lengths)):
        return canonical_build(chr1)
    known = _known_primary_lengths()
    inferred: set[str] = set()
    for contig, length in lengths.items():
        canon = chromosome_name(contig, prefixed=True, ignore_case=True)
        if canon not in known:
            continue
        matched = known[canon].get(length)
        if matched:
            inferred.add(matched)
    return next(iter(inferred)) if len(inferred) == 1 else None


def _vcf_header_build(header: str, lengths: Mapping[str, int]) -> str | None:
    """Canonical build declared by a VCF header's contig lengths or assembly lines."""
    return _primary_build_from_lengths(lengths) or canonical_build(
        vcf_metadata_build_hint(header)
    )


def _is_bgzf_file(source: str) -> bool:
    """Return whether ``source`` is an existing BGZF file without raising on missing paths."""
    if not Path(source).is_file():
        return False
    try:
        return is_bgzf(source)
    except WGSExtractError:
        return False


def _table_build(source: str, *, resource_source: str | None = None) -> str | None:
    """Infer a TSV annotation resource's genome build from header lines,
    an explicit genome/build column, or its filename."""
    header_build: str | None = None
    column_build: str | None = None
    last_header_cols: list[str] | None = None
    if Path(source).is_file():
        opener = (
            gzip.open
            if source.lower().endswith((".gz", ".bgz")) or _is_bgzf_file(source)
            else open
        )
        try:
            with opener(source, "rt", encoding="utf-8", errors="replace") as stream:
                for line in stream:
                    if line.startswith("##"):
                        if header_build is None:
                            found = canonical_build(build_from_path(line))
                            if found is None:
                                if _GNOMAD_V4_RE.search(line):
                                    found = "hg38"
                                elif _GNOMAD_V2_RE.search(line):
                                    found = "hg19"
                            header_build = found
                        continue
                    if line.startswith("#"):
                        last_header_cols = [
                            col.strip().lstrip("#").lower()
                            for col in line.rstrip("\r\n").split("\t")
                        ]
                        if header_build is None:
                            header_build = canonical_build(build_from_path(line))
                        continue
                    if last_header_cols:
                        for idx, name in enumerate(last_header_cols):
                            if name in _BUILD_COLUMN_NAMES:
                                row = line.rstrip("\r\n").split("\t")
                                if idx < len(row):
                                    val = row[idx].strip()
                                    column_build = canonical_build(
                                        val
                                    ) or canonical_build(build_from_path(val))
                                break
                    break
        except (OSError, zlib.error):
            pass
    if column_build:
        return column_build
    if header_build:
        return header_build
    return canonical_build(build_from_path(Path(resource_source or source).name))


def _sample_table_lines(source: str) -> list[str]:
    """Read representative rows from a BGZF or plain TSV without scanning the full file."""
    if not Path(source).is_file():
        return []
    if _is_bgzf_file(source):
        return _spread_lines(source)
    opener = gzip.open if source.lower().endswith((".gz", ".bgz")) else open
    lines: list[str] = []
    try:
        with opener(source, "rt", encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if not line.startswith("#"):
                    lines.append(line.rstrip("\r\n"))
                    if len(lines) >= _BUILD_SAMPLE_ROWS:
                        break
    except (OSError, zlib.error):
        return []
    return lines


def _check_table_coordinate_bounds(
    source: str,
    fields: Sequence[str],
    lengths: Mapping[str, int],
    resource_name: str,
    label: str,
) -> None:
    """Refuse a table whose sampled coordinates exceed the query/reference contig lengths."""
    if not lengths or "CHROM" not in fields or "POS" not in fields:
        return
    chrom_idx, pos_idx = fields.index("CHROM"), fields.index("POS")
    names: dict[str, str | None] = {}
    for line in _sample_table_lines(source):
        if not line or line.startswith("#"):
            continue
        row = line.rstrip("\r").split("\t")
        if len(row) <= max(chrom_idx, pos_idx):
            continue
        chrom = row[chrom_idx]
        if chrom not in names:
            names[chrom] = match_chromosome_name(chrom, lengths)
        matched = names[chrom]
        if not matched or not row[pos_idx].isdigit():
            continue
        pos = int(row[pos_idx])
        if pos > lengths[matched]:
            raise UsageError(
                f"{label} reference/build mismatch: {resource_name} has coordinate "
                f"{chrom}:{pos:,} beyond contig {matched} length {lengths[matched]:,}; "
                "the resource is likely for another genome build."
            )


def _warn_build_unverified(
    label: str,
    resource_name: str,
    query_build: str | None,
    resource_build: str | None,
) -> None:
    warn(
        "annotation_build_unverified",
        f"Could not verify genome build concordance between the query VCF and "
        f"{label} resource {resource_name} "
        f"(query build: {display_build(query_build) or 'unknown'}, "
        f"resource build: {display_build(resource_build) or 'unknown'}). "
        "Pass --ref with the matching reference FASTA to validate coordinates "
        "and REF alleles.",
        label=label,
        resource=resource_name,
        query_build=query_build,
        resource_build=resource_build,
    )


def check_annotation_build_concordance(
    query_vcf: str,
    resource: str,
    columns: str,
    label: str,
    *,
    reference: str | None = None,
    resource_source: str | None = None,
) -> None:
    """Verify build concordance between the query VCF (and reference FASTA, if
    provided) and the annotation resource before annotating.

    Runs for all annotators — including when ``reference`` is None and for
    non-REF/ALT coordinate tables such as user PhyloP/GERP tables. Refuses
    contradictory builds with UsageError, and warns when build concordance
    cannot be determined without a reference FASTA (or for non-REF/ALT tables).
    """
    query_header = vcf_detection_header(query_vcf)
    query_lengths = header_contig_lengths(query_header)
    query_build = _vcf_header_build(query_header, query_lengths)

    if reference:
        ref_lengths = reference_lengths(reference)
        ref_build = _primary_build_from_lengths(ref_lengths) or canonical_build(
            build_from_path(Path(reference).name)
        )
        if query_build and ref_build and query_build != ref_build:
            raise UsageError(
                f"{label} reference/build mismatch: query VCF is "
                f"{display_build(query_build)}, but reference FASTA "
                f"{Path(reference).name} is {display_build(ref_build)}."
            )
        expected_lengths: Mapping[str, int] = ref_lengths or query_lengths
        expected_build = query_build or ref_build
    else:
        expected_lengths = query_lengths
        expected_build = query_build

    resource_name = Path(resource_source or resource).name
    fields = [c for c in columns.split(",") if c]

    if is_vcf_path(resource, bcf=False):
        res_header = vcf_detection_header(resource)
        res_lengths = header_contig_lengths(res_header)
        shared_non_mito_match = False
        if expected_lengths and res_lengths:
            for contig, length in res_lengths.items():
                alias = match_chromosome_name(contig, expected_lengths)
                expected = expected_lengths.get(alias or "")
                if expected is None:
                    continue
                if expected != length:
                    if alias in MITOCHONDRIAL_ALIASES and {length, expected} == {
                        16569,
                        16571,
                    }:
                        continue
                    raise UsageError(
                        f"{label} reference/build mismatch: {resource_name} contig "
                        f"{contig} has length {length:,}, but the "
                        f"{'reference FASTA' if reference else 'query VCF'} has "
                        f"{expected:,}."
                    )
                if alias not in MITOCHONDRIAL_ALIASES:
                    shared_non_mito_match = True
        res_build = _vcf_header_build(res_header, res_lengths) or canonical_build(
            build_from_path(resource_name)
        )
        if expected_build and res_build and expected_build != res_build:
            raise UsageError(
                f"{label} reference/build mismatch: query VCF is "
                f"{display_build(expected_build)}, but {resource_name} is "
                f"{display_build(res_build)}."
            )
        if (
            not reference
            and not shared_non_mito_match
            and not (expected_build and res_build == expected_build)
        ):
            _warn_build_unverified(label, resource_name, expected_build, res_build)
        return

    res_build = _table_build(resource, resource_source=resource_source)
    if expected_build and res_build and expected_build != res_build:
        raise UsageError(
            f"{label} reference/build mismatch: query VCF is "
            f"{display_build(expected_build)}, but {resource_name} is "
            f"{display_build(res_build)}."
        )
    _check_table_coordinate_bounds(
        resource, fields, expected_lengths, resource_name, label
    )
    is_non_allele_table = "REF" not in fields or "ALT" not in fields
    if (not reference or is_non_allele_table) and (
        expected_build is None or res_build is None
    ):
        _warn_build_unverified(label, resource_name, expected_build, res_build)

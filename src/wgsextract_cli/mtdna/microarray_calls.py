# SPDX-License-Identifier: GPL-3.0-or-later
"""Haploid mtDNA calls from a consumer microarray RAW file, for Haplogrep 3.

Build and forward-strand orientation must be established by the file. Unusable
probes (no-calls, heterozygous MT calls, conflicting probes, indel codes,
unresolved strand, or chip coordinate conflicts) are left out of the tested
range rather than counted as reference or variant. The remaining calls are
compared against the bundled 16,569 bp rCRS sequence and formatted as an HSD
file with an explicit ``Range`` column covering only the called positions, so
Haplogrep 3 does not penalise unprobed sites.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from wgsextract_cli.core.microarray.raw_parse import (
    ParsedRawFile,
    is_forward_strand_raw,
    parse_raw_file,
    raw_stem,
)
from wgsextract_cli.core.microarray.raw_vcf_export import (
    checked_sites,
    checked_source_build,
)
from wgsextract_cli.core.microarray.revisions import header_builds
from wgsextract_cli.core.microarray.templates import _template_corrections
from wgsextract_cli.core.ref_library.mitochondrial import pinned_sequences
from wgsextract_cli.core.utils import UsageError, WGSExtractError

RCRS_LENGTH = 16569
RCRS_N_POSITION = 3107
MIN_RCRS_MATCH_RATE = 0.80
MIN_SITES_FOR_MATCH_CHECK = 10

MICROARRAY_LINEAGE_WARNING = (
    "Microarray RAW result files contain far fewer Y-DNA and mtDNA markers "
    "than whole-genome sequencing. Haplogroup calls from microarray files are "
    "broader and less certain, and files with Y or mtDNA markers stripped "
    "cannot be called."
)


@dataclass(frozen=True)
class MicroarrayMtCalls:
    """One microarray file's rCRS-checked mtDNA calls."""

    sample: str
    build: str
    build_evidence: str
    format: str
    called_positions: tuple[int, ...]
    variants: tuple[str, ...]
    positions: dict[str, int]
    rcrs_match_rate: float

    def format_range(self) -> str:
        """Compress sorted 1-based rCRS positions into a Haplogrep HSD Range string."""
        return _compress_ranges(self.called_positions)

    def to_hsd(self) -> str:
        """Return a two-line Haplogrep 3 HSD document (header + sample row)."""
        sample_id = _sanitize_hsd_field(self.sample) or "sample"
        range_field = self.format_range()
        polys = "\t".join(self.variants)
        row = f"{sample_id}\t{range_field}\t?\t{polys}"
        return f"SampleID\tRange\tHaplogroup\tPolymorphisms\n{row}\n"

    def record(self) -> dict[str, object]:
        return {
            "format": self.format,
            "build": self.build,
            "build_evidence": self.build_evidence,
            "mt_positions": self.positions,
            "mt_variants": len(self.variants),
            "rcrs_match_rate": round(self.rcrs_match_rate, 4),
        }


def _sanitize_hsd_field(value: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in value).strip(
        "_"
    )


def _compress_ranges(positions: Iterable[int]) -> str:
    """Format sorted 1-based positions as semicolon-separated ``start-end`` or ``pos`` tokens."""
    ordered = sorted(set(positions))
    if not ordered:
        return ""
    parts: list[str] = []
    start = prev = ordered[0]
    for pos in ordered[1:]:
        if pos == prev + 1:
            prev = pos
            continue
        parts.append(f"{start}-{prev}" if prev > start else str(start))
        start = prev = pos
    parts.append(f"{start}-{prev}" if prev > start else str(start))
    return ";".join(parts)


def _apply_mt_corrections(raw: ParsedRawFile) -> ParsedRawFile:
    """Relocate known Yoruba-offset MT probes to rCRS coordinates before site checks.

    Matches only exact ``(template, rsid, old_pos)`` triples from
    ``corrections.tsv``, so rows already on rCRS coordinates are never altered.
    Running before ``checked_sites`` lets duplicate-position checks catch any
    collision at the corrected rCRS coordinate.
    """
    best = raw.detection.best
    if not (best and not raw.detection.ambiguous and best.revision.template):
        return raw
    template = best.revision.template
    fixes = {
        (snp_id, int(old_pos)): int(new_pos)
        for (tpl, snp_id, old_pos), new_pos in _template_corrections().items()
        if tpl == template and old_pos.isdigit() and new_pos.isdigit()
    }
    if not fixes:
        return raw
    changed = False
    updated_rows = []
    for marker, raw_chrom, chrom, pos, allele in raw.rows:
        if chrom == "MT" and (new_pos := fixes.get((marker, pos))) is not None:
            updated_rows.append((marker, raw_chrom, chrom, new_pos, allele))
            changed = True
        else:
            updated_rows.append((marker, raw_chrom, chrom, pos, allele))
    return replace(raw, rows=updated_rows) if changed else raw


def read_microarray_mt(
    path: Path, *, build: str | None = None, template_roots: Sequence[str] = ()
) -> MicroarrayMtCalls:
    raw = _apply_mt_corrections(parse_raw_file(path, template_roots=template_roots))
    try:
        source, evidence = checked_source_build(raw, build, template_roots)
    except UsageError as error:
        if len(header_builds(raw.header)) > 1:
            raise
        if build:
            raise UsageError(
                f"--build {build} conflicts with the build {raw.filename} establishes."
            ) from error
        raise UsageError(
            f"{raw.filename} does not establish its genome build. Use the file as the "
            "vendor exported it, or pass --build from the vendor's documentation."
        ) from error
    if source not in ("hg19", "hg38"):
        raise UsageError(
            f"{raw.filename} uses {source}, whose mitochondrial coordinates are "
            "not established as the rCRS. Use a GRCh37/hg19 or GRCh38/hg38 "
            "microarray file."
        )
    if not is_forward_strand_raw(raw):
        raise UsageError(
            f"{raw.filename} does not establish forward-strand genotypes, so its "
            "mtDNA alleles cannot be compared with the rCRS."
        )
    sites, evidence = checked_sites(raw, source, evidence, template_roots)
    rcrs = pinned_sequences()[0]
    called_positions: list[int] = []
    variants: list[str] = []
    positions: Counter[str] = Counter()
    rcrs_matches = 0

    for site in sites:
        if site.chrom != "MT" or site.pos < 1 or site.pos > RCRS_LENGTH:
            continue
        if site.pos == RCRS_N_POSITION:
            positions["rcrs_n"] += 1
            continue
        status = site.status
        if status in ("ok", "palindrome_unresolved") and len(set(site.gt)) > 1:
            status = "heterozygous"
        if status != "ok":
            positions[status] += 1
            continue
        base = site.gt[0]
        ref_base = rcrs[site.pos - 1]
        if ref_base not in "ACGT":
            positions["rcrs_n"] += 1
            continue
        positions["called"] += 1
        called_positions.append(site.pos)
        if base == ref_base:
            rcrs_matches += 1
        else:
            variants.append(f"{site.pos}{base}")

    called = positions["called"]
    if not called:
        raise WGSExtractError(
            f"{raw.filename} has no mtDNA (chrM/MT) markers with a usable call. "
            "Some vendors leave chrM out of their RAW exports."
        )

    match_rate = rcrs_matches / called
    if called >= MIN_SITES_FOR_MATCH_CHECK and match_rate < MIN_RCRS_MATCH_RATE:
        raise WGSExtractError(
            f"Only {match_rate:.1%} of {called:,} called mtDNA positions in "
            f"{raw.filename} match the rCRS ({rcrs_matches:,} of {called:,}). "
            "The file may use non-rCRS mitochondrial coordinates or reverse-strand calls."
        )
    if called < MIN_SITES_FOR_MATCH_CHECK:
        from wgsextract_cli.core.results import warn

        warn(
            "mt_microarray_few_sites",
            f"Only {called} usable mtDNA position(s) were found in {raw.filename} "
            f"(fewer than {MIN_SITES_FOR_MATCH_CHECK}); rCRS coordinate agreement "
            "could not be verified.",
        )

    called_positions.sort()
    variants.sort(key=lambda token: int("".join(ch for ch in token if ch.isdigit())))
    return MicroarrayMtCalls(
        sample=raw_stem(path),
        build=source,
        build_evidence=evidence,
        format=raw.vendor_version,
        called_positions=tuple(called_positions),
        variants=tuple(variants),
        positions={"total": sum(positions.values()), **dict(sorted(positions.items()))},
        rcrs_match_rate=match_rate,
    )

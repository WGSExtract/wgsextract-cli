"""Convert a consumer microarray raw-data text file to a GRCh38 VCF conformed
to an imputation reference panel.

Steps:
1. Parse the vendor raw-data file (23andMe, AncestryDNA, FTDNA, MyHeritage, ...).
2. Detect its source reference build (or accept an explicit override).
3. Drop non-autosomal sites, no-calls, insertion/deletion codes (I/D),
   invalid genotypes and duplicate coordinates, correcting known vendor
   reverse-strand markers.
4. Lift over to GRCh38 when the source build is not GRCh38, complementing
   genotypes across inverted chain segments and dropping unmapped, ambiguous
   or colliding markers.
5. Conform alleles against the GRCh38 imputation panel VCFs (dropping
   palindromic A/T and C/G sites whose strand cannot be verified, flipping
   non-palindromic opposite-strand calls, and dropping allele mismatches) and
   write a bgzipped, tabix-indexed single-sample GRCh38 VCF.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from wgsextract_cli.core.bgzf import bgzip_command
from wgsextract_cli.core.builds import canonical_build
from wgsextract_cli.core.errors import DownloadRequired
from wgsextract_cli.core.microarray.raw_liftover import ChainLifter
from wgsextract_cli.core.microarray.raw_liftover_chains import (
    chain_directories,
    missing_chains_message,
    target_status,
    unavailable_message,
)
from wgsextract_cli.core.microarray.raw_parse import (
    COMPLEMENT,
    SNV_BASES,
    normalize_genotype,
    normalize_strand_for_ref,
    parse_raw_file,
)
from wgsextract_cli.core.ref_library.assets import resolve_reference_library
from wgsextract_cli.core.ref_library.models import sequence_lengths
from wgsextract_cli.core.utils import UsageError, WGSExtractError, run_command
from wgsextract_cli.core.variant_files import ensure_vcf_indexed

if TYPE_CHECKING:
    from wgsextract_cli.core.imputation_panel import ChromosomePanel

_AUTOSOMES = frozenset(str(c) for c in range(1, 23))
_INDEL_CHARS = frozenset({"I", "D"})
_NO_CALL_CHARS = frozenset({"-", "0", "N", "?"})
DROP_REASONS = (
    "non_autosomal",
    "no_call",
    "indel_code",
    "invalid_genotype",
    "duplicate",
    "liftover_dropped",
    "outside_requested_chromosomes",
    "not_in_panel",
    "multiallelic_panel_site",
    "strand_ambiguous",
    "allele_mismatch",
)


@dataclass
class RawConversionReport:
    """Summary of converting a microarray raw-data file to a panel-conformed VCF."""

    source_build: str
    vendor: str
    sample: str
    total_markers: int = 0
    kept_sites: int = 0
    strand_flipped: int = 0
    liftover_inverted: int = 0
    dropped: Counter[str] = field(default_factory=Counter)

    @property
    def dropped_total(self) -> int:
        return sum(self.dropped.values())

    def to_dict(self) -> dict[str, object]:
        return {
            "source_build": self.source_build,
            "vendor": self.vendor,
            "sample": self.sample,
            "total_markers": self.total_markers,
            "kept_sites": self.kept_sites,
            "strand_flipped": self.strand_flipped,
            "liftover_inverted": self.liftover_inverted,
            "dropped_total": self.dropped_total,
            "dropped_by_reason": {
                reason: int(self.dropped.get(reason, 0)) for reason in DROP_REASONS
            },
        }


def _sanitize_sample_name(path: Path) -> str:
    stem = path.name
    for suffix in (".txt.gz", ".csv.gz", ".tsv.gz", ".zip", ".txt", ".csv", ".tsv"):
        if stem.lower().endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("_")
    return cleaned or "SAMPLE"


def _is_unconfirmed_build_source(build_source: str | None) -> bool:
    if build_source is None:
        return False
    cleaned = build_source.strip().lower()
    return not cleaned or cleaned.startswith(("assumed", "unknown"))


def _resolve_source_build(
    detected: str | None,
    override: str | None,
    *,
    build_source: str | None = None,
) -> str:
    if override:
        canon = canonical_build(override)
        if canon in {"hg18", "hg19", "hg38", "t2t"}:
            return canon
        raise UsageError(
            f"Unsupported --build {override!r} for microarray imputation; "
            "use hg18, hg19, hg38, or t2t."
        )
    if detected and not _is_unconfirmed_build_source(build_source):
        canon = canonical_build(detected)
        if canon in {"hg18", "hg19", "hg38", "t2t"}:
            return canon
    raise UsageError(
        "Could not determine the reference build of the microarray raw-data file. "
        "Pass --build (hg18, hg19, hg38, or t2t)."
    )


def _lift_autosomal_markers(
    markers: dict[tuple[str, int], tuple[str, str]],
    source_build: str,
    reflib: str | None,
    report: RawConversionReport,
) -> dict[tuple[str, int], tuple[str, str]]:
    """Lift autosomal markers ``{(chrom_num, pos): (rsid, gt)}`` to GRCh38."""
    if source_build == "hg38":
        return markers

    resolved_reflib = resolve_reference_library(reflib)
    status = target_status(source_build, "hg38", chain_directories(resolved_reflib))
    if status.state == "missing":
        raise DownloadRequired(missing_chains_message(status, source_build))
    if status.state != "ready":
        raise WGSExtractError(unavailable_message(source_build, "hg38"))

    lifter = ChainLifter(status.steps)
    placed: list[tuple[str, int, int, str, str, bool]] = []
    # Positions no marker may be kept at: shared by distinct source sites, or
    # candidate destinations of an ambiguous marker (matching raw_liftover.py).
    clashing: set[tuple[str, int]] = set()
    for (chrom, pos), (rsid, gt) in markers.items():
        outcome = lifter.lift(f"chr{chrom}", pos)
        if outcome.reason is not None:
            report.dropped["liftover_dropped"] += 1
            clashing.update((chrom, claim) for claim in outcome.claims)
            continue
        placed.append((chrom, pos, outcome.position, rsid, gt, outcome.inverted))

    claims: dict[tuple[str, int], int] = {}
    for chrom, source_pos, target_pos, _rsid, _gt, _inverted in placed:
        key = (chrom, target_pos)
        if claims.setdefault(key, source_pos) != source_pos:
            clashing.add(key)

    lifted: dict[tuple[str, int], tuple[str, str]] = {}
    for chrom, _source_pos, target_pos, rsid, gt, inverted in placed:
        key = (chrom, target_pos)
        if key in clashing:
            report.dropped["liftover_dropped"] += 1
            continue
        final_gt = gt.translate(COMPLEMENT) if inverted else gt
        if inverted:
            report.liftover_inverted += 1
        lifted[key] = (rsid, final_gt)
    return lifted


def _panel_sites_and_length(
    panel_vcf: Path, chrom: str
) -> tuple[int | None, dict[int, list[tuple[str, str, str]]], set[int]]:
    """Return ``(contig_length, {pos: [(id, ref, alt), ...]}, multiallelic_positions)``.

    Every record in ``panel_vcf`` is tracked without overwriting earlier records so
    split multiallelic sites (e.g. ``A/G`` and ``A/C`` at the same coordinate) are
    identified and never silently collapsed to the last allele pair.
    """
    header = run_command(
        ["bcftools", "view", "-h", str(panel_vcf)], capture_output=True
    ).stdout
    length = sequence_lengths(header).get(chrom)
    query = run_command(
        [
            "bcftools",
            "query",
            "-f",
            "%POS\t%ID\t%REF\t%ALT\n",
            str(panel_vcf),
        ],
        capture_output=True,
    ).stdout
    sites: dict[int, list[tuple[str, str, str]]] = {}
    seen_positions: set[int] = set()
    multiallelic_positions: set[int] = set()
    for line in query.splitlines():
        parts = line.split("\t")
        if len(parts) != 4:
            continue
        pos_s, var_id, ref, alt = parts
        pos = int(pos_s)
        ref_u, alt_u = ref.upper(), alt.upper()
        if pos in seen_positions or "," in alt_u:
            multiallelic_positions.add(pos)
        seen_positions.add(pos)
        if (
            len(ref_u) == 1
            and len(alt_u) == 1
            and ref_u in SNV_BASES
            and alt_u in SNV_BASES
            and ref_u != alt_u
        ):
            sites.setdefault(pos, []).append((var_id or ".", ref_u, alt_u))
    return length, sites, multiallelic_positions


def _encode_gt(gt: str, ref: str, alt: str) -> str:
    a, b = gt[0], gt[1]
    if a == ref and b == ref:
        return "0/0"
    if a == alt and b == alt:
        return "1/1"
    return "0/1"


def convert_raw_to_panel_vcf(
    raw_path: Path | str,
    panels: Sequence[ChromosomePanel],
    out_vcf: Path,
    *,
    reflib: str | None = None,
    build: str | None = None,
    sample_name: str | None = None,
    threads: str = "1",
) -> RawConversionReport:
    """Convert ``raw_path`` into a bgzipped, indexed GRCh38 VCF at ``out_vcf``
    conformed to ``panels``."""
    source = Path(raw_path).expanduser()
    if not source.is_file():
        raise UsageError(f"Microarray raw-data file not found: {source}")

    raw = parse_raw_file(source)
    source_build = _resolve_source_build(
        raw.build, build, build_source=raw.build_source
    )
    sample = sample_name or _sanitize_sample_name(source)
    vendor = raw.vendor_version or "unknown"
    report = RawConversionReport(
        source_build=source_build,
        vendor=vendor,
        sample=sample,
        total_markers=len(raw.rows),
    )

    quirks = (
        raw.strand_quirks
        if source_build == "hg19" and not raw.detection.ambiguous
        else {}
    )
    cleaned: dict[tuple[str, int], tuple[str, str]] = {}
    for rsid, _raw_chrom, chrom, pos, allele in raw.rows:
        if chrom not in _AUTOSOMES:
            report.dropped["non_autosomal"] += 1
            continue
        raw_upper = (allele or "").strip().upper()
        if not raw_upper or set(raw_upper) <= _NO_CALL_CHARS:
            report.dropped["no_call"] += 1
            continue
        if any(ch in _INDEL_CHARS for ch in raw_upper):
            report.dropped["indel_code"] += 1
            continue
        gt, _was_haploid = normalize_genotype(allele)
        if len(gt) != 2 or not (set(gt) <= SNV_BASES):
            report.dropped["invalid_genotype"] += 1
            continue
        gt = normalize_strand_for_ref(gt, quirks.get((rsid, chrom, pos)))
        key = (chrom, pos)
        if key in cleaned:
            report.dropped["duplicate"] += 1
            continue
        cleaned[key] = (rsid or ".", gt)

    lifted = _lift_autosomal_markers(cleaned, source_build, reflib, report)
    requested_chroms = {
        panel.chrom[3:] if panel.chrom.startswith("chr") else panel.chrom: panel
        for panel in panels
    }

    by_chrom: dict[str, list[tuple[int, str, str]]] = {}
    for (chrom, pos), (rsid, gt) in lifted.items():
        if chrom not in requested_chroms:
            report.dropped["outside_requested_chromosomes"] += 1
            continue
        by_chrom.setdefault(chrom, []).append((pos, rsid, gt))

    header_contigs: list[str] = []
    vcf_records: list[str] = []
    for panel in panels:
        bare = panel.chrom[3:] if panel.chrom.startswith("chr") else panel.chrom
        length, sites, multiallelic_positions = _panel_sites_and_length(
            panel.panel, panel.chrom
        )
        if length is not None:
            header_contigs.append(f"##contig=<ID={panel.chrom},length={length}>")
        else:
            header_contigs.append(f"##contig=<ID={panel.chrom}>")
        entries = sorted(by_chrom.get(bare, ()), key=lambda item: item[0])
        for pos, rsid, gt in entries:
            panel_records = sites.get(pos)
            if pos in multiallelic_positions or (
                panel_records is not None and len(panel_records) != 1
            ):
                report.dropped["multiallelic_panel_site"] += 1
                continue
            if not panel_records:
                report.dropped["not_in_panel"] += 1
                continue
            panel_id, ref, alt = panel_records[0]
            if ref.translate(COMPLEMENT) == alt:
                report.dropped["strand_ambiguous"] += 1
                continue
            alleles = {ref, alt}
            if set(gt) <= alleles:
                matched_gt = gt
            elif set(gt.translate(COMPLEMENT)) <= alleles:
                matched_gt = gt.translate(COMPLEMENT)
                report.strand_flipped += 1
            else:
                report.dropped["allele_mismatch"] += 1
                continue
            encoded = _encode_gt(matched_gt, ref, alt)
            var_id = rsid if rsid and rsid != "." else panel_id
            vcf_records.append(
                f"{panel.chrom}\t{pos}\t{var_id}\t{ref}\t{alt}\t.\tPASS\t.\tGT\t{encoded}\n"
            )
            report.kept_sites += 1

    if report.kept_sites == 0:
        reasons = ", ".join(f"{k}={v}" for k, v in sorted(report.dropped.items()) if v)
        raise WGSExtractError(
            f"No usable microarray sites matched the requested GRCh38 imputation "
            f"panel ({report.total_markers} markers read; dropped: {reasons or 'none'})."
        )

    plain_vcf = out_vcf.with_suffix("") if out_vcf.suffix == ".gz" else out_vcf
    with plain_vcf.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write("##fileformat=VCFv4.2\n")
        handle.write(
            f"##source=wgsextract-cli raw-to-vcf (vendor={vendor}, build={source_build})\n"
        )
        for line in header_contigs:
            handle.write(f"{line}\n")
        handle.write('##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n')
        handle.write(
            f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{sample}\n"
        )
        handle.writelines(vcf_records)

    run_command(bgzip_command("-f", str(plain_vcf), threads=threads))
    gz_path = Path(f"{plain_vcf}.gz")
    if gz_path != out_vcf:
        gz_path.replace(out_vcf)
    ensure_vcf_indexed(str(out_vcf))

    reasons_text = ", ".join(f"{k}={v}" for k, v in sorted(report.dropped.items()) if v)
    logging.info(
        "Converted microarray raw file %s (%s, %s -> GRCh38): kept %d panel sites "
        "(%d strand-flipped), dropped %d (%s).",
        source.name,
        vendor,
        source_build,
        report.kept_sites,
        report.strand_flipped,
        report.dropped_total,
        reasons_text or "none",
    )
    return report

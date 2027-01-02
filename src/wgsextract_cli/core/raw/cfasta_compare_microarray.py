"""Convert a cFASTA (``.cfa`` / ``.bfa``) to match a microarray RAW file and compare."""

from __future__ import annotations

import tempfile
from dataclasses import replace
from pathlib import Path

from wgsextract_cli import __version__
from wgsextract_cli.core.builds import canonical_build, major_build_name
from wgsextract_cli.core.chromosomes import chromosome_name
from wgsextract_cli.core.microarray.raw_compare import (
    RawCompareSummary,
    compare_raw_files,
)
from wgsextract_cli.core.microarray.raw_liftover import (
    lift_raw_file,
    provenance_line,
)
from wgsextract_cli.core.microarray.raw_liftover_chains import (
    chain_directories,
    missing_chains_message,
    target_status,
    unavailable_message,
)
from wgsextract_cli.core.microarray.raw_parse import (
    INDEL_BASES,
    SNV_BASES,
    ParsedRawFile,
    build_key,
    is_par_raw_chrom,
    normalize_genotype,
    parse_raw_file,
)
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.core.variant_files import match_chromosome_name

from ._io import parse_region_spec
from .consensus_codes import (
    DELETION_CHARS,
    INSERTION_FLAG_LOWER,
    decode_consensus_base,
    strip_insertion_flag,
)
from .reader import ConsensusFastaReader, SiteCall
from .segment_match import DEFAULT_MIN_CM, DEFAULT_MIN_SNPS


def _microarray_alleles(genotype: str) -> tuple[str, str] | None:
    """Decode a normalized microarray SNV genotype (e.g. 'AG', 'A', '--') into a pair."""
    canon, is_nocall = normalize_genotype(genotype)
    if is_nocall:
        return None
    if len(canon) == 1 and canon in SNV_BASES:
        return (canon, canon)
    if len(canon) == 2 and canon[0] in SNV_BASES and canon[1] in SNV_BASES:
        return (canon[0], canon[1])
    return None


def _build_header_comment(build: str | None) -> str:
    b = (build or "").lower()
    if "38" in b:
        return "# build 38\n"
    if "37" in b or "19" in b:
        return "# build 37\n"
    if "36" in b or "18" in b:
        return "# build 36\n"
    if "t2t" in b or "chm13" in b:
        return "# build T2T-CHM13\n"
    return ""


def _cfasta_site_to_microarray_gt(call: SiteCall | None, raw_gt_template: str) -> str:
    """Convert one cFASTA site call into a microarray RAW genotype string."""
    if call is None or call.is_unread:
        return "--"
    u = call.upper_code
    if u == "I":
        return "II"
    if u == "E":
        return "DD"
    if u == "L":
        return "DI"
    if u in DELETION_CHARS or call.has_insertion:
        # If the microarray template marker is an I/D indel, map deletions/insertions cleanly
        canon_tpl, tpl_nocall = normalize_genotype(raw_gt_template)
        if not tpl_nocall and any(ch in INDEL_BASES for ch in canon_tpl):
            if call.has_insertion and u not in DELETION_CHARS:
                return "II"
            if u == "-":
                return "DD"
            return "DI"
        return "--"
    a1, a2 = call.alleles
    if a1 in SNV_BASES and a2 in SNV_BASES:
        return f"{a1}{a2}"
    return "--"


def cfasta_to_microarray_raw(
    cfasta_path: Path,
    parsed_chip: ParsedRawFile,
    dest_path: Path,
    *,
    region: str | None = None,
) -> tuple[Path, str | None]:
    """Project a cFASTA (``.cfa`` / ``.bfa``) onto the exact marker set of ``parsed_chip``.

    Writes a 4-column TSV microarray RAW file (``rsid\\tchromosome\\tposition\\tgenotype``)
    at ``dest_path`` so ``compare_raw_files`` can perform a full microarray-to-microarray
    comparison.
    """
    with ConsensusFastaReader(cfasta_path) as reader:
        cfasta_build = reader.build
        known = set(reader.main_contigs)
        region_chrom: str | None = None
        region_start1 = 1
        region_end1: int | None = None
        if region:
            raw_c, region_start1, region_end1 = parse_region_spec(
                region, known_contigs=known
            )
            if known:
                region_chrom = reader.resolve_contig(raw_c)
                if region_chrom is None:
                    raise WGSExtractError(
                        f"Region contig '{raw_c}' not found in '{cfasta_path.name}'."
                    )
            else:
                region_chrom = chromosome_name(raw_c, prefixed=False)
        queries: list[tuple[str, int]] = []
        row_meta: list[tuple[str, str, int, str, str]] = []
        for rsid, raw_chrom, norm_chrom, pos, raw_gt in parsed_chip.rows:
            if pos <= 0:
                continue
            eff_chrom = (
                "X"
                if (is_par_raw_chrom(raw_chrom) or is_par_raw_chrom(norm_chrom))
                else chromosome_name(norm_chrom, prefixed=False)
            )
            if region_chrom is not None:
                matched = reader.resolve_contig(eff_chrom) if known else eff_chrom
                if matched != region_chrom:
                    continue
                if pos < region_start1:
                    continue
                if region_end1 is not None and pos > region_end1:
                    continue
            queries.append((eff_chrom, pos))
            row_meta.append((rsid, raw_chrom, pos, eff_chrom, raw_gt))

        site_calls: dict[tuple[str, int], SiteCall] = {}
        if reader.indexed:
            site_calls = reader.fetch_sites(queries, include_insertions=False)
        else:
            needed: dict[str, set[int]] = {}
            for eff_chrom, pos in queries:
                needed.setdefault(eff_chrom, set()).add(pos)
            needed_keys = list(needed)
            for hdr, seq, _ins in reader.iter_contigs():
                for raw_c in needed_keys:
                    if match_chromosome_name(raw_c, [hdr.name]) is None:
                        continue
                    for pos in needed[raw_c]:
                        if 1 <= pos <= len(seq):
                            ch = seq[pos - 1]
                            u = strip_insertion_flag(ch)
                            alleles = (
                                ("N", "N")
                                if u in ("I", "E", "L")
                                else decode_consensus_base(ch)
                            )
                            site_calls[(raw_c, pos)] = SiteCall(
                                chrom=hdr.name,
                                pos=pos,
                                code=ch,
                                alleles=alleles,
                                has_insertion=ch in INSERTION_FLAG_LOWER,
                                insertion=None,
                            )

    with dest_path.open("w", encoding="utf-8", newline="\n") as out:
        out.write("# This data file was projected from a consensus FASTA (cFASTA).\n")
        out.write(_build_header_comment(cfasta_build))
        out.write("# rsid\tchromosome\tposition\tgenotype\n")
        for rsid, raw_chrom, pos, eff_chrom, raw_gt in row_meta:
            gt = _cfasta_site_to_microarray_gt(site_calls.get((eff_chrom, pos)), raw_gt)
            out.write(f"{rsid}\t{raw_chrom}\t{pos}\t{gt}\n")

    return dest_path, cfasta_build


def compare_cfasta_as_microarray(
    cfasta_path: Path,
    chip_path: Path,
    *,
    cfasta_is_first: bool,
    region: str | None = None,
    template_roots: list[str] | None = None,
    min_cm: float = DEFAULT_MIN_CM,
    min_snps: int = DEFAULT_MIN_SNPS,
    prevent_hard_breaks: bool = False,
    include_segments: bool = True,
    reflib: Path | None = None,
) -> RawCompareSummary:
    """Convert ``cfasta_path`` to the same microarray form as ``chip_path`` and run
    a microarray-to-microarray comparison via :func:`compare_raw_files`."""
    roots = template_roots or []
    parsed_chip = parse_raw_file(chip_path, template_roots=roots)
    with ConsensusFastaReader(cfasta_path) as probe_reader:
        cfa_build_raw = probe_reader.build
    cfa_b = canonical_build(cfa_build_raw) or build_key(cfa_build_raw)
    chip_b = canonical_build(parsed_chip.build) or build_key(parsed_chip.build)
    chip_build_determined = parsed_chip.build_source != "assumed default"

    liftover_note: str | None = None
    with tempfile.TemporaryDirectory(prefix="wgse_cfasta_to_raw_") as tmpdir:
        effective_chip_path = chip_path
        effective_parsed_chip = parsed_chip
        if cfa_b and chip_b and cfa_b != chip_b:
            if not chip_build_determined:
                cfa_label = major_build_name(cfa_b) or cfa_b
                raise WGSExtractError(
                    f"Cannot lift {chip_path.name} to match cFASTA ({cfa_label}): "
                    "the microarray file does not declare a reference build."
                )
            dirs = chain_directories(str(reflib) if reflib else None)
            status = target_status(chip_b, cfa_b, dirs)
            cfa_label = major_build_name(cfa_b) or cfa_b
            chip_label = major_build_name(chip_b) or chip_b
            if status.state != "ready":
                detail = (
                    missing_chains_message(status, chip_b)
                    if status.state == "missing"
                    else unavailable_message(chip_b, cfa_b)
                )
                raise WGSExtractError(
                    f"Cannot compare cFASTA ({cfa_label}) against "
                    f"microarray RAW ({chip_label}) without "
                    f"lifting over the microarray file. {detail}"
                )
            lifted_path = Path(tmpdir) / f"{chip_path.stem}_lifted_{cfa_b}.txt"
            tally = lift_raw_file(
                chip_path,
                lifted_path,
                status.steps,
                target=cfa_b,
                provenance=provenance_line(cfa_b, __version__),
                strand_quirks=parsed_chip.strand_quirks,
            )
            effective_chip_path = lifted_path
            effective_parsed_chip = parse_raw_file(lifted_path, template_roots=roots)
            liftover_note = (
                f"Lifted {chip_path.name} from {chip_label} to "
                f"{cfa_label} ({tally.lifted:,} of {tally.total:,} "
                f"markers kept) to match {cfasta_path.name}."
            )

        projected_path = Path(tmpdir) / f"{cfasta_path.stem}_projected.txt"
        _, cfasta_build = cfasta_to_microarray_raw(
            cfasta_path, effective_parsed_chip, projected_path, region=region
        )
        if cfasta_is_first:
            summary = compare_raw_files(
                projected_path,
                effective_chip_path,
                template_roots=roots,
                min_cm=min_cm,
                min_snps=min_snps,
                prevent_hard_breaks=prevent_hard_breaks,
                include_segments=include_segments,
                reflib=reflib,
            )
            f1 = replace(
                summary.file1,
                filename=cfasta_path.name,
                vendor_version=f"cFASTA -> {parsed_chip.vendor_version}",
                build=cfasta_build or summary.file1.build,
            )
            f2 = replace(summary.file2, filename=chip_path.name)
            return replace(summary, file1=f1, file2=f2, liftover_note=liftover_note)
        summary = compare_raw_files(
            effective_chip_path,
            projected_path,
            template_roots=roots,
            min_cm=min_cm,
            min_snps=min_snps,
            prevent_hard_breaks=prevent_hard_breaks,
            include_segments=include_segments,
            reflib=reflib,
        )
        f1 = replace(summary.file1, filename=chip_path.name)
        f2 = replace(
            summary.file2,
            filename=cfasta_path.name,
            vendor_version=f"cFASTA -> {parsed_chip.vendor_version}",
            build=cfasta_build or summary.file2.build,
        )
        return replace(summary, file1=f1, file2=f2, liftover_note=liftover_note)

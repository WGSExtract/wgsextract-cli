"""Direct comparison between a ``.dfna`` / ``.dfna.gz`` file and a microarray RAW export."""

from __future__ import annotations

from pathlib import Path

from wgsextract_cli.core.chromosomes import chromosome_name
from wgsextract_cli.core.microarray.raw_parse import (
    INDEL_BASES,
    SNV_BASES,
    build_key,
    is_par_raw_chrom,
    normalize_chrom,
    normalize_genotype,
    normalize_strand_for_ref,
    parse_raw_file,
)
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.core.variant_files import match_chromosome_name

from ._io import parse_region_spec
from .dfasta_compare_models import (
    CompareContigStats,
    CompareFileSummary,
    CompareMismatch,
    DfastaCompareSummary,
    _classify_pair,
    _ContigAcc,
    _sum_contigs,
)
from .diploid_codes import (
    DELETION_CHARS,
    INSERTION_FLAG_LOWER,
    decode_diploid_base,
)
from .reader import DiploidFastaReader, SiteCall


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


def _resolve_dfna_contig_cached(
    reader: DiploidFastaReader,
    cache: dict[str, str | None],
    chrom: str,
) -> str | None:
    if chrom in cache:
        return cache[chrom]
    resolved = reader.resolve_contig(chrom)
    cache[chrom] = resolved
    return resolved


def compare_dfasta_and_microarray(
    dfna_path: Path,
    chip_path: Path,
    *,
    dfna_is_first: bool,
    region: str | None,
    max_mismatches: int,
    template_roots: list[str] | None,
) -> DfastaCompareSummary:
    """Compare one ``.dfna``/``.dfna.gz`` file directly against a microarray RAW export."""
    warnings: list[str] = []
    mismatches: list[CompareMismatch] = []
    truncated = False

    parsed_chip = parse_raw_file(chip_path, template_roots=template_roots or [])
    chip_info = CompareFileSummary(
        filename=chip_path.name,
        kind="microarray",
        sample=chip_path.stem,
        build=parsed_chip.build,
        reference_code=None,
        vendor=parsed_chip.vendor_version,
    )

    with DiploidFastaReader(dfna_path) as reader:
        dfna_info = CompareFileSummary(
            filename=dfna_path.name,
            kind="dfasta",
            sample=reader.sample,
            build=reader.build,
            reference_code=reader.reference_code,
        )
        b_dfna = build_key(reader.build)
        b_chip = build_key(parsed_chip.build)
        build_mismatch = bool(b_dfna and b_chip and b_dfna != b_chip)
        if build_mismatch:
            warnings.append(
                f"Reference builds differ ({reader.build} vs {parsed_chip.build}); "
                "positional comparison across builds is unreliable."
            )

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
                        f"Region contig '{raw_c}' not found in '{dfna_path.name}'."
                    )
            else:
                region_chrom = normalize_chrom(raw_c)

        resolve_cache: dict[str, str | None] = {}
        chip_rows: list[tuple[str, int, str, str]] = []
        for rsid, raw_chrom, norm_chrom, pos, raw_gt in parsed_chip.rows:
            if pos <= 0:
                continue
            eff_chrom = (
                "X"
                if (is_par_raw_chrom(raw_chrom) or is_par_raw_chrom(norm_chrom))
                else chromosome_name(norm_chrom, prefixed=False)
            )
            if region_chrom is not None:
                matched = (
                    _resolve_dfna_contig_cached(reader, resolve_cache, eff_chrom)
                    if known
                    else normalize_chrom(eff_chrom)
                )
                if matched != region_chrom:
                    continue
                if pos < region_start1:
                    continue
                if region_end1 is not None and pos > region_end1:
                    continue
            gt_adj = normalize_strand_for_ref(
                raw_gt.strip().upper(),
                parsed_chip.strand_quirks.get((rsid, norm_chrom, pos)),
            )
            chip_rows.append((eff_chrom, pos, rsid, gt_adj))

        site_calls: dict[tuple[str, int], SiteCall] = {}
        if reader.indexed:
            site_calls = reader.fetch_sites(
                [(chrom, pos) for chrom, pos, _, _ in chip_rows],
                include_insertions=False,
            )
        else:
            needed: dict[str, set[int]] = {}
            for chrom, pos, _, _ in chip_rows:
                needed.setdefault(chrom, set()).add(pos)
            needed_keys = list(needed)
            for hdr, seq, _ins in reader.iter_contigs():
                for raw_c in needed_keys:
                    if match_chromosome_name(raw_c, [hdr.name]) is None:
                        continue
                    for pos in needed[raw_c]:
                        if 1 <= pos <= len(seq):
                            ch = seq[pos - 1]
                            site_calls[(raw_c, pos)] = SiteCall(
                                chrom=hdr.name,
                                pos=pos,
                                code=ch,
                                alleles=decode_diploid_base(ch),
                                has_insertion=ch in INSERTION_FLAG_LOWER,
                                insertion=None,
                            )

        accs_by_chrom: dict[str, _ContigAcc] = {}
        for chrom, pos, rsid, raw_gt in chip_rows:
            call = site_calls.get((chrom, pos))
            if call is None:
                continue
            acc = accs_by_chrom.get(chrom)
            if acc is None:
                acc = _ContigAcc(chrom)
                accs_by_chrom[chrom] = acc
            acc.sites_evaluated += 1

            canon_gt, chip_nocall = normalize_genotype(raw_gt)
            chip_indel = not chip_nocall and any(ch in INDEL_BASES for ch in canon_gt)
            chip_pair = (
                None if (chip_nocall or chip_indel) else _microarray_alleles(canon_gt)
            )
            dfna_non_snv = (
                call.upper_code in DELETION_CHARS or call.has_insertion
            ) and not call.is_unread

            if chip_indel or (not chip_nocall and chip_pair is None) or dfna_non_snv:
                acc.non_snv_skipped += 1
                continue

            dfna_unread = call.is_unread
            if dfna_unread and chip_nocall:
                acc.both_unread += 1
                continue
            if dfna_unread:
                if dfna_is_first:
                    acc.only_file2_called += 1
                else:
                    acc.only_file1_called += 1
                continue
            if chip_nocall or chip_pair is None:
                if dfna_is_first:
                    acc.only_file1_called += 1
                else:
                    acc.only_file2_called += 1
                continue

            acc.both_called += 1
            cat = _classify_pair(call.alleles, chip_pair)
            if cat == "exact_match":
                acc.exact_matches += 1
            else:
                if cat == "partial_match":
                    acc.partial_matches += 1
                else:
                    acc.mismatches += 1
                if len(mismatches) < max_mismatches:
                    d_str = f"{call.code} ({call.alleles[0]}/{call.alleles[1]})"
                    c_str = raw_gt
                    mismatches.append(
                        CompareMismatch(
                            chrom=chrom,
                            pos=pos,
                            rsid=rsid,
                            kind="microarray_site",
                            file1_call=d_str if dfna_is_first else c_str,
                            file2_call=c_str if dfna_is_first else d_str,
                            category=cat,
                        )
                    )
                else:
                    truncated = True

    frozen: tuple[CompareContigStats, ...] = tuple(
        acc.freeze() for acc in accs_by_chrom.values()
    )
    return DfastaCompareSummary(
        mode="dfasta_vs_microarray",
        file1=dfna_info if dfna_is_first else chip_info,
        file2=chip_info if dfna_is_first else dfna_info,
        region=region,
        build_mismatch=build_mismatch,
        warnings=tuple(warnings),
        totals=_sum_contigs(frozen),
        contigs=frozen,
        mismatches=tuple(mismatches),
        mismatches_truncated=truncated,
    )

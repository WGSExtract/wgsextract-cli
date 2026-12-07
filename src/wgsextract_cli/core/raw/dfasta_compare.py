"""Pairwise genotype comparison for diploid consensus FASTA (``.dfna``) files.

Supports:
1. ``dfasta_vs_dfasta`` — coordinate-aligned comparison of two ``.dfna``/``.dfna.gz``
   files (SNVs, deletions, and insertion contigs) with fast equal-chunk skipping.
2. ``dfasta_vs_microarray`` — direct comparison of a ``.dfna``/``.dfna.gz`` file
   against any consumer microarray RAW export (23andMe, AncestryDNA, FTDNA,
   MyHeritage, LivingDNA, CombinedKit) in either argument order.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from wgsextract_cli.core.builds import canonical_build
from wgsextract_cli.core.microarray.raw_parse import (
    SNV_BASES,
    normalize_strand_for_ref,
    parse_raw_file,
)
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.core.variant_files import match_chromosome_name

from ._io import InsertionContig, parse_region_spec
from .diploid_codes import (
    DELETION_CHARS,
    INSERTION_FLAG_LOWER,
    decode_diploid_base,
)
from .reader import DiploidFastaReader, SiteCall, is_dfasta_file

_CHUNK_SIZE = 65_536
_SUBCHUNK_SIZE = 256
_DEFAULT_MAX_MISMATCHES = 100_000


@dataclass(frozen=True)
class CompareFileSummary:
    """Metadata summary for one input file in a ``raw compare`` run."""

    filename: str
    kind: str  # "dfasta" or "microarray"
    sample: str
    build: str | None
    reference_code: str | None
    vendor: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "file": self.filename,
            "kind": self.kind,
            "sample": self.sample,
            "build": self.build,
            "reference_code": self.reference_code,
            "vendor": self.vendor,
        }


@dataclass(frozen=True)
class CompareMismatch:
    """One discordant site recorded for the mismatches TSV."""

    chrom: str
    pos: int
    rsid: str
    kind: str  # "snv_or_del", "insertion", "microarray_site"
    file1_call: str
    file2_call: str
    category: str  # "partial_match", "mismatch", "insertion_mismatch", "only_file1_ins", "only_file2_ins"


@dataclass(frozen=True)
class CompareContigStats:
    """Concordance statistics for one contig (or the 'all' total row)."""

    name: str
    sites_evaluated: int
    both_called: int
    both_unread: int
    only_file1_called: int
    only_file2_called: int
    exact_matches: int
    partial_matches: int
    mismatches: int
    non_snv_skipped: int
    insertion_matches: int
    insertion_mismatches: int

    @property
    def matching_pct(self) -> float | None:
        return (
            (100.0 * self.exact_matches / self.both_called)
            if self.both_called > 0
            else None
        )

    @property
    def allele_concordance_pct(self) -> float | None:
        if self.both_called <= 0:
            return None
        shared = 2 * self.exact_matches + self.partial_matches
        return 100.0 * shared / (2 * self.both_called)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "sites_evaluated": self.sites_evaluated,
            "both_called": self.both_called,
            "both_unread": self.both_unread,
            "only_file1_called": self.only_file1_called,
            "only_file2_called": self.only_file2_called,
            "exact_matches": self.exact_matches,
            "partial_matches": self.partial_matches,
            "mismatches": self.mismatches,
            "non_snv_skipped": self.non_snv_skipped,
            "insertion_matches": self.insertion_matches,
            "insertion_mismatches": self.insertion_mismatches,
            "matching_pct": round(self.matching_pct, 4)
            if self.matching_pct is not None
            else None,
            "allele_concordance_pct": round(self.allele_concordance_pct, 4)
            if self.allele_concordance_pct is not None
            else None,
        }


@dataclass(frozen=True)
class DfastaCompareSummary:
    """Complete result of :func:`compare_dfasta_files`."""

    mode: str  # "dfasta_vs_dfasta" or "dfasta_vs_microarray"
    file1: CompareFileSummary
    file2: CompareFileSummary
    region: str | None
    build_mismatch: bool
    warnings: tuple[str, ...]
    totals: CompareContigStats
    contigs: tuple[CompareContigStats, ...]
    mismatches: tuple[CompareMismatch, ...]
    mismatches_truncated: bool
    mismatches_file: str | None = None

    def with_mismatches_file(self, filename: str) -> DfastaCompareSummary:
        return DfastaCompareSummary(
            mode=self.mode,
            file1=self.file1,
            file2=self.file2,
            region=self.region,
            build_mismatch=self.build_mismatch,
            warnings=self.warnings,
            totals=self.totals,
            contigs=self.contigs,
            mismatches=self.mismatches,
            mismatches_truncated=self.mismatches_truncated,
            mismatches_file=filename,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "file1": self.file1.to_dict(),
            "file2": self.file2.to_dict(),
            "region": self.region,
            "build_mismatch": self.build_mismatch,
            "warnings": list(self.warnings),
            "totals": self.totals.to_dict(),
            "contigs": [c.to_dict() for c in self.contigs],
            "mismatches_recorded": len(self.mismatches),
            "mismatches_truncated": self.mismatches_truncated,
            "mismatches_file": self.mismatches_file,
        }


class _ContigAcc:
    __slots__ = (
        "name",
        "sites_evaluated",
        "both_called",
        "both_unread",
        "only_file1_called",
        "only_file2_called",
        "exact_matches",
        "partial_matches",
        "mismatches",
        "non_snv_skipped",
        "insertion_matches",
        "insertion_mismatches",
    )

    def __init__(self, name: str) -> None:
        self.name = name
        self.sites_evaluated = 0
        self.both_called = 0
        self.both_unread = 0
        self.only_file1_called = 0
        self.only_file2_called = 0
        self.exact_matches = 0
        self.partial_matches = 0
        self.mismatches = 0
        self.non_snv_skipped = 0
        self.insertion_matches = 0
        self.insertion_mismatches = 0

    def freeze(self) -> CompareContigStats:
        return CompareContigStats(
            name=self.name,
            sites_evaluated=self.sites_evaluated,
            both_called=self.both_called,
            both_unread=self.both_unread,
            only_file1_called=self.only_file1_called,
            only_file2_called=self.only_file2_called,
            exact_matches=self.exact_matches,
            partial_matches=self.partial_matches,
            mismatches=self.mismatches,
            non_snv_skipped=self.non_snv_skipped,
            insertion_matches=self.insertion_matches,
            insertion_mismatches=self.insertion_mismatches,
        )


def _classify_pair(a1: tuple[str, str], a2: tuple[str, str]) -> str:
    """Return ``exact_match``, ``partial_match``, or ``mismatch`` for two allele pairs."""
    s1 = tuple(sorted(a1))
    s2 = tuple(sorted(a2))
    if s1 == s2:
        return "exact_match"
    # Unordered multiset overlap: 1 shared allele -> partial_match, 0 -> mismatch.
    if s1[0] == s2[0] or s1[0] == s2[1] or s1[1] == s2[0] or s1[1] == s2[1]:
        return "partial_match"
    return "mismatch"


def _insertion_key(ins: InsertionContig | None) -> str:
    if ins is None:
        return ""
    if ins.anchor_alleles is not None:
        return "/".join(sorted(ins.anchor_alleles))
    if ins.alleles is not None:
        return "/".join(sorted(ins.alleles))
    return ins.seq.upper()


def _compare_equal_chunk(
    acc: _ContigAcc,
    chrom: str,
    chunk: str,
    start1: int,
    ins1: dict[int, InsertionContig],
    ins2: dict[int, InsertionContig],
    records: list[CompareMismatch],
    max_mismatches: int,
    truncated_flag: list[bool],
) -> None:
    """Fast path when two chunks are byte-identical."""
    n_cnt = chunk.count("N") + chunk.count("n")
    acc.sites_evaluated += len(chunk)
    acc.both_unread += n_cnt
    acc.both_called += len(chunk) - n_cnt
    acc.exact_matches += len(chunk) - n_cnt
    # Even when main sequence chars match, lowercase insertion anchors may have different inserted sequences.
    if not chunk.isupper():
        for idx, ch in enumerate(chunk):
            if ch in INSERTION_FLAG_LOWER:
                pos1 = start1 + idx
                k1 = _insertion_key(ins1.get(pos1))
                k2 = _insertion_key(ins2.get(pos1))
                if k1 == k2:
                    acc.insertion_matches += 1
                else:
                    acc.insertion_mismatches += 1
                    if len(records) < max_mismatches:
                        records.append(
                            CompareMismatch(
                                chrom=chrom,
                                pos=pos1,
                                rsid=".",
                                kind="insertion",
                                file1_call=f"{ch}+{k1 or '?'}",
                                file2_call=f"{ch}+{k2 or '?'}",
                                category="insertion_mismatch",
                            )
                        )
                    else:
                        truncated_flag[0] = True


def _compare_diff_chunk(
    acc: _ContigAcc,
    chrom: str,
    seq1: str,
    seq2: str,
    start1: int,
    ins1: dict[int, InsertionContig],
    ins2: dict[int, InsertionContig],
    records: list[CompareMismatch],
    max_mismatches: int,
    truncated_flag: list[bool],
) -> None:
    """Compare two equal-length chunks that differ at >=1 position."""
    length = len(seq1)
    for offset in range(0, length, _SUBCHUNK_SIZE):
        s1 = seq1[offset : offset + _SUBCHUNK_SIZE]
        s2 = seq2[offset : offset + _SUBCHUNK_SIZE]
        if s1 == s2:
            _compare_equal_chunk(
                acc,
                chrom,
                s1,
                start1 + offset,
                ins1,
                ins2,
                records,
                max_mismatches,
                truncated_flag,
            )
            continue
        for i, (c1, c2) in enumerate(zip(s1, s2, strict=True)):
            pos1 = start1 + offset + i
            acc.sites_evaluated += 1
            u1 = c1.upper()
            u2 = c2.upper()
            un1 = u1 == "N"
            un2 = u2 == "N"
            if un1 and un2:
                acc.both_unread += 1
                continue
            if un1:
                acc.only_file2_called += 1
                continue
            if un2:
                acc.only_file1_called += 1
                continue

            acc.both_called += 1
            if u1 == u2:
                acc.exact_matches += 1
            else:
                p1 = decode_diploid_base(u1)
                p2 = decode_diploid_base(u2)
                cat = _classify_pair(p1, p2)
                if cat == "partial_match":
                    acc.partial_matches += 1
                else:
                    acc.mismatches += 1
                if len(records) < max_mismatches:
                    records.append(
                        CompareMismatch(
                            chrom=chrom,
                            pos=pos1,
                            rsid=".",
                            kind="snv_or_del",
                            file1_call=f"{c1} ({p1[0]}/{p1[1]})",
                            file2_call=f"{c2} ({p2[0]}/{p2[1]})",
                            category=cat,
                        )
                    )
                else:
                    truncated_flag[0] = True

            # Insertion comparison when either file has a lowercase insertion anchor.
            h1 = c1 in INSERTION_FLAG_LOWER
            h2 = c2 in INSERTION_FLAG_LOWER
            if h1 or h2:
                k1 = _insertion_key(ins1.get(pos1)) if h1 else ""
                k2 = _insertion_key(ins2.get(pos1)) if h2 else ""
                if h1 and h2 and k1 == k2:
                    acc.insertion_matches += 1
                else:
                    acc.insertion_mismatches += 1
                    cat_ins = (
                        "insertion_mismatch"
                        if (h1 and h2)
                        else ("only_file1_ins" if h1 else "only_file2_ins")
                    )
                    if len(records) < max_mismatches:
                        records.append(
                            CompareMismatch(
                                chrom=chrom,
                                pos=pos1,
                                rsid=".",
                                kind="insertion",
                                file1_call=f"{c1}+{k1}" if h1 else c1,
                                file2_call=f"{c2}+{k2}" if h2 else c2,
                                category=cat_ins,
                            )
                        )
                    else:
                        truncated_flag[0] = True


def _compare_dfasta_pair(
    path1: Path,
    path2: Path,
    *,
    region: str | None,
    max_mismatches: int,
) -> DfastaCompareSummary:
    warnings: list[str] = []
    mismatches: list[CompareMismatch] = []
    truncated_flag = [False]
    contig_accs: list[_ContigAcc] = []

    with DiploidFastaReader(path1) as r1, DiploidFastaReader(path2) as r2:
        info1 = CompareFileSummary(
            filename=path1.name,
            kind="dfasta",
            sample=r1.sample,
            build=r1.build,
            reference_code=r1.reference_code,
        )
        info2 = CompareFileSummary(
            filename=path2.name,
            kind="dfasta",
            sample=r2.sample,
            build=r2.build,
            reference_code=r2.reference_code,
        )
        b1 = canonical_build(r1.build or "") if r1.build else None
        b2 = canonical_build(r2.build or "") if r2.build else None
        build_mismatch = bool(b1 and b2 and b1 != b2)
        if build_mismatch:
            warnings.append(
                f"Reference builds differ ({r1.build} vs {r2.build}); coordinates may not align."
            )

        if r1.indexed and r2.indexed:
            # Indexed comparison: supports --region directly and chunked low-RAM streaming.
            contig_pairs: list[tuple[str, str, int, int]] = []
            if region:
                raw_c, start1, end1 = parse_region_spec(
                    region, known_contigs=set(r1.main_contigs)
                )
                c1 = r1.resolve_contig(raw_c)
                c2 = r2.resolve_contig(raw_c)
                if c1 is None or c2 is None:
                    raise WGSExtractError(
                        f"Region contig '{raw_c}' is not present in both dFASTA files."
                    )
                e1 = r1.main_contigs[c1]
                e2 = r2.main_contigs[c2]
                max_len = min(e1.length, e2.length)
                hi = max_len if end1 is None else min(end1, max_len)
                if start1 < 1 or start1 > hi:
                    raise WGSExtractError(f"Invalid region bounds '{region}'.")
                contig_pairs.append((c1, c2, start1, hi))
            else:
                for c1, e1 in r1.main_contigs.items():
                    c2 = r2.resolve_contig(c1)
                    if c2 is None:
                        continue
                    e2 = r2.main_contigs[c2]
                    if e1.length != e2.length:
                        warnings.append(
                            f"Contig '{c1}' length differs ({e1.length:,} vs {e2.length:,} bp); "
                            f"comparing overlapping prefix {min(e1.length, e2.length):,} bp."
                        )
                    contig_pairs.append((c1, c2, 1, min(e1.length, e2.length)))

            for c1, c2, start1, end1 in contig_pairs:
                acc = _ContigAcc(c1)
                e1 = r1.main_contigs[c1]
                e2 = r2.main_contigs[c2]
                pos = start1
                while pos <= end1:
                    chunk_end = min(pos + _CHUNK_SIZE - 1, end1)
                    s1 = r1.fetch_raw_slice(e1, pos - 1, chunk_end)
                    s2 = r2.fetch_raw_slice(e2, pos - 1, chunk_end)
                    ins1: dict[int, InsertionContig] = {}
                    ins2: dict[int, InsertionContig] = {}
                    if not s1.isupper():
                        for idx, ch in enumerate(s1):
                            if ch in INSERTION_FLAG_LOWER:
                                p = pos + idx
                                if ic := r1.fetch_insertion(c1, p):
                                    ins1[p] = ic
                    if not s2.isupper():
                        for idx, ch in enumerate(s2):
                            if ch in INSERTION_FLAG_LOWER:
                                p = pos + idx
                                if ic := r2.fetch_insertion(c2, p):
                                    ins2[p] = ic
                    if s1 == s2:
                        _compare_equal_chunk(
                            acc,
                            c1,
                            s1,
                            pos,
                            ins1,
                            ins2,
                            mismatches,
                            max_mismatches,
                            truncated_flag,
                        )
                    else:
                        _compare_diff_chunk(
                            acc,
                            c1,
                            s1,
                            s2,
                            pos,
                            ins1,
                            ins2,
                            mismatches,
                            max_mismatches,
                            truncated_flag,
                        )
                    pos = chunk_end + 1
                contig_accs.append(acc)
        else:
            # Unindexed streaming comparison.
            if region:
                raise WGSExtractError(
                    "--region requires indexed .dfna files (.fai, plus .gzi for .dfna.gz)."
                )
            seqs2: dict[str, tuple[str, dict[int, InsertionContig]]] = {}
            for hdr2, seq2, ins2 in r2.iter_contigs():
                seqs2[hdr2.name] = (seq2, ins2)
            names2 = list(seqs2)
            for hdr1, seq1, ins1 in r1.iter_contigs():
                c2 = match_chromosome_name(hdr1.name, names2)
                if c2 is None:
                    continue
                seq2, ins2 = seqs2[c2]
                if len(seq1) != len(seq2):
                    warnings.append(
                        f"Contig '{hdr1.name}' length differs ({len(seq1):,} vs {len(seq2):,} bp)."
                    )
                ov = min(len(seq1), len(seq2))
                acc = _ContigAcc(hdr1.name)
                for offset in range(0, ov, _CHUNK_SIZE):
                    s1 = seq1[offset : offset + _CHUNK_SIZE]
                    s2 = seq2[offset : offset + _CHUNK_SIZE]
                    if s1 == s2:
                        _compare_equal_chunk(
                            acc,
                            hdr1.name,
                            s1,
                            offset + 1,
                            ins1,
                            ins2,
                            mismatches,
                            max_mismatches,
                            truncated_flag,
                        )
                    else:
                        _compare_diff_chunk(
                            acc,
                            hdr1.name,
                            s1,
                            s2,
                            offset + 1,
                            ins1,
                            ins2,
                            mismatches,
                            max_mismatches,
                            truncated_flag,
                        )
                contig_accs.append(acc)

    frozen = tuple(acc.freeze() for acc in contig_accs)
    totals = _sum_contigs(frozen)
    return DfastaCompareSummary(
        mode="dfasta_vs_dfasta",
        file1=info1,
        file2=info2,
        region=region,
        build_mismatch=build_mismatch,
        warnings=tuple(warnings),
        totals=totals,
        contigs=frozen,
        mismatches=tuple(mismatches),
        mismatches_truncated=truncated_flag[0],
    )


def _microarray_alleles(genotype: str) -> tuple[str, str] | None:
    """Decode a normalized microarray SNV genotype (e.g. 'AG', 'A', '--') into a pair."""
    gt = genotype.strip().upper()
    if not gt or gt in {"--", "00", "NN", "-", "0", "N"}:
        return None
    if len(gt) == 1 and gt in SNV_BASES:
        return (gt, gt)
    if len(gt) == 2 and gt[0] in SNV_BASES and gt[1] in SNV_BASES:
        return (gt[0], gt[1])
    return None


def _compare_dfasta_and_microarray(
    dfna_path: Path,
    chip_path: Path,
    *,
    dfna_is_first: bool,
    region: str | None,
    max_mismatches: int,
    template_roots: list[str] | None,
) -> DfastaCompareSummary:
    warnings: list[str] = []
    mismatches: list[CompareMismatch] = []
    truncated_flag = [False]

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
        b_dfna = canonical_build(reader.build or "") if reader.build else None
        b_chip = canonical_build(parsed_chip.build or "") if parsed_chip.build else None
        build_mismatch = bool(b_dfna and b_chip and b_dfna != b_chip)
        if build_mismatch:
            warnings.append(
                f"Reference builds differ ({reader.build} vs {parsed_chip.build}); "
                "positional comparison across builds is unreliable."
            )

        # Filter chip markers by optional --region.
        region_chrom: str | None = None
        region_start1 = 1
        region_end1: int | None = None
        if region:
            known = set(reader.main_contigs)
            raw_c, region_start1, region_end1 = parse_region_spec(
                region, known_contigs=known
            )
            region_chrom = reader.resolve_contig(raw_c) if known else raw_c

        chip_rows: list[tuple[str, int, str, str]] = []
        for rsid, _raw_chrom, norm_chrom, pos, raw_gt in parsed_chip.rows:
            if pos <= 0:
                continue
            if region_chrom is not None:
                matched = (
                    reader.resolve_contig(norm_chrom)
                    if reader.main_contigs
                    else norm_chrom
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
            chip_rows.append((norm_chrom, pos, rsid, gt_adj))

        # Fetch dFASTA calls at all chip coordinates.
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
            for hdr, seq, _ins in reader.iter_contigs():
                for raw_c, positions in needed.items():
                    if match_chromosome_name(raw_c, [hdr.name]) is None:
                        continue
                    for pos in positions:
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
            acc = accs_by_chrom.get(chrom)
            if acc is None:
                acc = _ContigAcc(chrom)
                accs_by_chrom[chrom] = acc

            call = site_calls.get((chrom, pos))
            if call is None:
                continue
            acc.sites_evaluated += 1

            # Non-SNV microarray alleles (I/D) or dFASTA deletions/insertions at SNP probes.
            chip_gt_u = raw_gt.strip().upper()
            chip_nocall = chip_gt_u in {"", "--", "00", "NN", "-", "0", "N"}
            chip_pair = None if chip_nocall else _microarray_alleles(chip_gt_u)
            dfna_non_snv = (
                call.upper_code in DELETION_CHARS or call.has_insertion
            ) and not call.is_unread

            if (not chip_nocall and chip_pair is None) or dfna_non_snv:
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
                if len(records := mismatches) < max_mismatches:
                    d_str = f"{call.code} ({call.alleles[0]}/{call.alleles[1]})"
                    c_str = raw_gt
                    records.append(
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
                    truncated_flag[0] = True

    frozen = tuple(acc.freeze() for acc in accs_by_chrom.values())
    totals = _sum_contigs(frozen)
    return DfastaCompareSummary(
        mode="dfasta_vs_microarray",
        file1=dfna_info if dfna_is_first else chip_info,
        file2=chip_info if dfna_is_first else dfna_info,
        region=region,
        build_mismatch=build_mismatch,
        warnings=tuple(warnings),
        totals=totals,
        contigs=frozen,
        mismatches=tuple(mismatches),
        mismatches_truncated=truncated_flag[0],
    )


def _sum_contigs(contigs: tuple[CompareContigStats, ...]) -> CompareContigStats:
    return CompareContigStats(
        name="all",
        sites_evaluated=sum(c.sites_evaluated for c in contigs),
        both_called=sum(c.both_called for c in contigs),
        both_unread=sum(c.both_unread for c in contigs),
        only_file1_called=sum(c.only_file1_called for c in contigs),
        only_file2_called=sum(c.only_file2_called for c in contigs),
        exact_matches=sum(c.exact_matches for c in contigs),
        partial_matches=sum(c.partial_matches for c in contigs),
        mismatches=sum(c.mismatches for c in contigs),
        non_snv_skipped=sum(c.non_snv_skipped for c in contigs),
        insertion_matches=sum(c.insertion_matches for c in contigs),
        insertion_mismatches=sum(c.insertion_mismatches for c in contigs),
    )


def compare_dfasta_files(
    path1: str | Path,
    path2: str | Path,
    *,
    region: str | None = None,
    max_mismatches: int = _DEFAULT_MAX_MISMATCHES,
    template_roots: list[str] | None = None,
) -> DfastaCompareSummary:
    """Compare two ``.dfna`` files, or one ``.dfna`` file and one microarray RAW file."""
    p1 = Path(path1)
    p2 = Path(path2)
    d1 = is_dfasta_file(p1)
    d2 = is_dfasta_file(p2)
    if not d1 and not d2:
        raise WGSExtractError(
            "Neither input is a diploid consensus FASTA (.dfna); for two "
            "microarray RAW files use 'wgsextract microarray compare'."
        )
    if d1 and d2:
        return _compare_dfasta_pair(
            p1, p2, region=region, max_mismatches=max_mismatches
        )
    if d1:
        return _compare_dfasta_and_microarray(
            p1,
            p2,
            dfna_is_first=True,
            region=region,
            max_mismatches=max_mismatches,
            template_roots=template_roots,
        )
    return _compare_dfasta_and_microarray(
        p2,
        p1,
        dfna_is_first=False,
        region=region,
        max_mismatches=max_mismatches,
        template_roots=template_roots,
    )

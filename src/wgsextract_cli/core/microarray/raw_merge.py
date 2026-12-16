"""Multi-file merge engine for consumer microarray RAW genotype files.

Merges 2 to 10 consumer RAW exports (plain text, gzip, or ZIP; 4-column TSV/CSV
or 5-column AncestryDNA) into a single 23andMe-style 4-column superkit TSV,
reconciling XY PAR (always diploid) vs male non-PAR X / Y / MT (haploid),
normalizing known ``strand.tsv`` vendor reverse-strand quirks when resolving
disagreements, and applying a configurable conflict resolution policy
(``nocall``, ``priority``, or ``majority``).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from wgsextract_cli.core.builds import display_build
from wgsextract_cli.core.microarray.raw_parse import (
    COMPLEMENT,
    INDEL_BASES,
    ParsedRawFile,
    build_key,
    is_par_raw_chrom,
    is_x_par,
    known_build_for_par,
    normalize_genotype,
    normalize_strand_for_ref,
    parse_raw_file,
)
from wgsextract_cli.core.microarray.revisions import template_id_cache
from wgsextract_cli.core.microarray.templates import chr_to_int, sort_alleles
from wgsextract_cli.core.par_regions import is_par_x
from wgsextract_cli.core.utils import UsageError, WGSExtractError

MIN_MERGE_FILES = 2
MAX_MERGE_FILES = 10
CONFLICT_POLICIES = ("nocall", "priority", "majority")
INLINE_CONFLICT_LIMIT = 100

_PRIMARY_MERGE_CHROMS = (*(str(i) for i in range(1, 23)), "X", "XY", "Y", "MT")
_PRIMARY_RANK = {c: idx for idx, c in enumerate(_PRIMARY_MERGE_CHROMS)}
_OUTPUT_CHROM_RANK = {
    **{str(i): i for i in range(1, 23)},
    "X": 23,
    "Y": 24,
    "MT": 25,
}


@dataclass(frozen=True)
class MergeInputStats:
    """Per-file summary statistics and merge contribution counts."""

    index: int
    filename: str
    md5: str
    vendor_version: str
    build: str | None
    build_source: str
    karyotype: str | None
    x_haploid: bool
    total_snps: int
    nocalls: int
    skipped_lines: int
    par_probes: int
    par_encoding: str
    unique_calls: int = 0
    contributed_calls: int = 0
    conflicts_involved: int = 0

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["inferred_sex"] = data.pop("karyotype")
        data.pop("x_haploid")
        return data


@dataclass(frozen=True)
class ChromMergeStats:
    """Per-chromosome merge breakdown (with XY PAR tracked separately from X)."""

    chrom: str
    total: int
    called: int
    nocall: int
    single_file: int
    agreed: int
    conflicts: int
    ploidy_mode: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ConflictRecord:
    """One site where two or more input files reported disagreeing genotypes."""

    rsid: str
    chrom: str
    pos: int
    file_calls: tuple[tuple[int, str], ...]
    resolved_gt: str
    notes: str

    def calls_text(self) -> str:
        return ", ".join(f"F{idx}:{gt}" for idx, gt in self.file_calls)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rsid": self.rsid,
            "chrom": self.chrom,
            "pos": self.pos,
            "file_calls": {f"F{idx}": gt for idx, gt in self.file_calls},
            "resolved": self.resolved_gt,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class VendorExportSummary:
    """Summary for an optional vendor-template export produced from the superkit."""

    format_name: str
    filename: str
    autosomal_sites: int
    autosomal_called: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class MergedRow:
    """One resolved marker row to emit into the merged superkit."""

    rsid: str
    chrom: str
    pos: int
    genotype: str
    is_indel: bool
    is_par: bool = False
    source_rsids: tuple[str, ...] = ()


@dataclass(frozen=True)
class RawMergeSummary:
    """Complete result of merging 2-10 consumer microarray RAW files."""

    merged_on: str
    build: str
    conflict_policy: str
    karyotype: str | None
    karyotype_mismatch: bool
    par_reconciled: bool
    inputs: tuple[MergeInputStats, ...]
    total_snps: int
    called_snps: int
    nocall_snps: int
    single_file_called: int
    multi_file_agreed: int
    conflicts: int
    conflicts_resolved_called: int
    strand_normalized: int
    chromosomes: tuple[ChromMergeStats, ...]
    conflict_records: tuple[ConflictRecord, ...]
    x_haploid_merge: bool = False
    inline_conflict_limit: int = INLINE_CONFLICT_LIMIT
    output_file: str | None = None
    conflicts_file: str | None = None
    vendor_exports: tuple[VendorExportSummary, ...] = ()

    def with_output_files(
        self,
        *,
        output_file: str,
        conflicts_file: str,
        vendor_exports: Sequence[VendorExportSummary] = (),
    ) -> RawMergeSummary:
        return replace(
            self,
            output_file=output_file,
            conflicts_file=conflicts_file,
            vendor_exports=tuple(vendor_exports),
        )

    def to_dict(self) -> dict[str, Any]:
        inline = len(self.conflict_records) < self.inline_conflict_limit
        data = asdict(self)
        data["inferred_sex"] = data.pop("karyotype")
        data["sex_mismatch"] = data.pop("karyotype_mismatch")
        data.pop("x_haploid_merge")
        data.pop("conflict_records")
        data["inputs"] = [item.to_dict() for item in self.inputs]
        data["chromosomes"] = [c.to_dict() for c in self.chromosomes]
        data["vendor_exports"] = [v.to_dict() for v in self.vendor_exports]
        data["conflicts_inline"] = inline
        data["conflicting_snps"] = (
            [c.to_dict() for c in self.conflict_records] if inline else []
        )
        return data


@dataclass(slots=True)
class _FileObs:
    file_index: int
    rsids: list[str]
    alleles: list[str]
    quirk_alleles: list[str | None]


@dataclass(slots=True)
class _ChromAccum:
    total: int = 0
    called: int = 0
    nocall: int = 0
    single_file: int = 0
    agreed: int = 0
    conflicts: int = 0


def _chrom_sort_key(chrom: str) -> tuple[int, int, str]:
    return (_PRIMARY_RANK.get(chrom, 100), chr_to_int(chrom), chrom)


def _output_chrom_sort_key(row: MergedRow) -> tuple[int, str, int, int, str]:
    return (
        _OUTPUT_CHROM_RANK.get(row.chrom, 100),
        row.chrom,
        row.pos,
        1 if row.is_indel else 0,
        row.rsid,
    )


def _canonical_gt(allele: str, *, is_haploid: bool) -> str:
    """Canonical genotype for merge comparison and 2-letter superkit output."""
    if is_haploid:
        if len(allele) == 1:
            return allele + allele
        if len(allele) == 2 and allele[0] == allele[1]:
            return allele
        return sort_alleles(allele)
    return sort_alleles(allele) if len(allele) == 2 else allele


def _pick_rsid(candidates: Sequence[str], chrom: str, pos: int) -> str:
    """Prefer the first standard ``rs*`` ID, else first non-placeholder ID."""
    fallback: str | None = None
    for cid in candidates:
        cleaned = cid.strip()
        if not cleaned or cleaned == ".":
            continue
        if cleaned.lower().startswith("rs"):
            return cleaned
        if fallback is None:
            fallback = cleaned
    return fallback or f"chr{chrom}_{pos}"


def _is_pair_strand_flip(gt1: str, gt2: str) -> bool:
    if len(gt1) != len(gt2) or len(gt1) not in (1, 2):
        return False
    comp = gt1.translate(COMPLEMENT)
    if len(comp) == 2:
        comp = sort_alleles(comp)
    return comp == gt2


def _inspect_file_meta(
    file_index: int, parsed: ParsedRawFile
) -> tuple[
    MergeInputStats, list[tuple[str, str, int, str, bool, bool, bool, str | None]]
]:
    """Classify rows for one input file and collect per-file ploidy/PAR metadata."""
    build = parsed.build
    par_build = known_build_for_par(parsed)
    strand_quirks = parsed.strand_quirks
    nocalls = 0
    par_explicit = 0
    par_lumped_x = 0
    x_non_par_called = 0
    x_non_par_het = 0
    x_non_par_hap = 0
    x_non_par_dip = 0
    y_total = 0
    y_called = 0

    classified: list[tuple[str, str, int, str, bool, bool, bool, str | None]] = []
    for rsid, raw_chrom, norm_chrom, pos, raw_gt in parsed.rows:
        explicit_par = is_par_raw_chrom(raw_chrom)
        if explicit_par:
            par_status: bool | None = True
            out_chrom = "X"
            par_explicit += 1
        elif norm_chrom == "X":
            par_status = is_par_x(pos, par_build)
            if par_status is True:
                out_chrom = "X"
                par_lumped_x += 1
            else:
                out_chrom = "X"
        else:
            par_status = False
            out_chrom = norm_chrom

        allele, is_nocall = normalize_genotype(raw_gt)
        if is_nocall:
            nocalls += 1
        quirk_allele: str | None = None
        is_indel = False
        if not is_nocall:
            is_indel = allele[0] in INDEL_BASES
            if not is_indel and pos >= 1:
                quirk = strand_quirks.get((rsid, norm_chrom, pos))
                if quirk is not None:
                    normalized = normalize_strand_for_ref(allele, quirk)
                    if normalized != allele:
                        quirk_allele = normalized
            if out_chrom == "X" and par_status is False:
                x_non_par_called += 1
                if len(allele) == 1:
                    x_non_par_hap += 1
                else:
                    x_non_par_dip += 1
                    if allele[0] != allele[1]:
                        x_non_par_het += 1
        if out_chrom == "Y":
            y_total += 1
            if not is_nocall:
                y_called += 1

        if pos > 0:
            classified.append(
                (
                    rsid,
                    out_chrom,
                    pos,
                    allele,
                    is_nocall,
                    is_indel,
                    explicit_par,
                    quirk_allele,
                )
            )

    x_haploid = x_non_par_called > 0 and (
        x_non_par_hap > x_non_par_dip
        or (x_non_par_called >= 50 and (x_non_par_het / x_non_par_called) < 0.05)
    )
    karyotype: str | None = None
    if x_non_par_called >= 50:
        y_call_rate = (y_called / y_total) if y_total else 0.0
        if x_haploid and (y_total == 0 or y_call_rate >= 0.15):
            karyotype = "Male (XY)"
        elif not x_haploid and (y_total == 0 or y_call_rate < 0.25):
            karyotype = "Female (XX)"

    if par_explicit and par_lumped_x:
        par_encoding = "mixed"
    elif par_explicit:
        par_encoding = "explicit"
    elif par_lumped_x:
        par_encoding = "lumped_in_x"
    else:
        par_encoding = "none"

    stats = MergeInputStats(
        index=file_index,
        filename=parsed.filename,
        md5=parsed.md5,
        vendor_version=parsed.vendor_version,
        build=build,
        build_source=parsed.build_source,
        karyotype=karyotype,
        x_haploid=x_haploid,
        total_snps=len(parsed.rows),
        nocalls=nocalls,
        skipped_lines=parsed.skipped_lines,
        par_probes=par_explicit + par_lumped_x,
        par_encoding=par_encoding,
    )
    return stats, classified


def _obs_distinct_calls(
    obs: _FileObs, *, is_haploid: bool, use_quirk: bool
) -> list[str]:
    """Ordered distinct canonical calls observed within one file at a site."""
    seen: list[str] = []
    for allele, quirk in zip(obs.alleles, obs.quirk_alleles, strict=True):
        chosen = quirk if (use_quirk and quirk is not None) else allele
        canon = _canonical_gt(chosen, is_haploid=is_haploid)
        if canon not in seen:
            seen.append(canon)
    return seen


def _resolve_site(
    observations: list[_FileObs],
    *,
    is_indel: bool,
    is_haploid: bool,
    conflict_policy: str,
) -> tuple[str, bool, bool, str, tuple[tuple[int, str], ...]]:
    """Resolve one bucket of per-file observations.

    Returns ``(resolved_gt, is_conflict, used_strand_quirk, note, file_calls)``.
    """

    def _collect(use_quirk: bool) -> list[tuple[int, list[str]]]:
        return [
            (
                obs.file_index,
                _obs_distinct_calls(obs, is_haploid=is_haploid, use_quirk=use_quirk),
            )
            for obs in observations
        ]

    per_file = _collect(False)
    raw_all_gts = {gt for _, gts in per_file for gt in gts}

    used_quirk = False
    if (
        len(raw_all_gts) > 1
        and not is_indel
        and any(q is not None for obs in observations for q in obs.quirk_alleles)
    ):
        alt_per_file = _collect(True)
        if len({gt for _, gts in alt_per_file for gt in gts}) < len(raw_all_gts):
            per_file = alt_per_file
            used_quirk = True

    all_gts = {gt for _, gts in per_file for gt in gts}
    file_calls = tuple((idx, "/".join(gts)) for idx, gts in per_file)
    unambiguous = [(idx, gts[0]) for idx, gts in per_file if len(gts) == 1]
    any_intra_conflict = len(unambiguous) < len(per_file)

    if len(all_gts) == 1 and not any_intra_conflict:
        return per_file[0][1][0], False, used_quirk, "", file_calls

    # Conflict across files or among duplicate probes within an input file.
    if conflict_policy == "priority":
        resolved = unambiguous[0][1] if unambiguous else "--"
    elif conflict_policy == "majority":
        if unambiguous:
            counts = Counter(gt for _, gt in unambiguous)
            top_gt, top_n = counts.most_common(1)[0]
            # Denominator is all files with calls at this site so a minority
            # ambiguous file cannot block a strict >50% clean majority, while a
            # 1-clean vs 1-ambiguous tie stays "--".
            resolved = top_gt if (top_n * 2 > len(per_file)) else "--"
        else:
            resolved = "--"
    else:
        resolved = "--"

    cross_gts = {gt for _, gt in unambiguous}
    if any_intra_conflict and len(cross_gts) <= 1 and len(per_file) == 1:
        note = "Conflicting duplicate probes within an input file"
    elif any_intra_conflict:
        note = (
            "Disagreement across input files (includes intra-file duplicate conflict)"
        )
    elif not is_indel and len(all_gts) == 2:
        g1, g2 = sorted(all_gts)
        note = (
            "Disagreement across input files (possible strand flip)"
            if _is_pair_strand_flip(g1, g2)
            else "Disagreement across input files"
        )
    else:
        note = "Disagreement across input files"

    return resolved, True, used_quirk, note, file_calls


def merge_raw_files(
    paths: Sequence[str | Path],
    *,
    conflict: str = "nocall",
    template_roots: Sequence[str] = (),
    merged_on: str | None = None,
) -> tuple[RawMergeSummary, list[MergedRow]]:
    """Merge 2-10 consumer microarray RAW files and return ``(summary, rows)``."""
    if len(paths) < MIN_MERGE_FILES:
        raise UsageError(
            f"microarray merge needs at least {MIN_MERGE_FILES} input files "
            f"(got {len(paths)})."
        )
    if len(paths) > MAX_MERGE_FILES:
        raise UsageError(
            f"microarray merge supports at most {MAX_MERGE_FILES} input files "
            f"(got {len(paths)})."
        )
    if conflict not in CONFLICT_POLICIES:
        raise UsageError(
            f"Unknown --conflict policy {conflict!r}; choose from: "
            f"{', '.join(CONFLICT_POLICIES)}."
        )

    with template_id_cache(template_roots):
        parsed_files = [parse_raw_file(p, template_roots=template_roots) for p in paths]

    # Reject inputs whose genome build was neither declared nor detected so a
    # headerless GRCh38/NCBI36 file is never silently merged as assumed GRCh37.
    unknown_build_files = [
        pf.filename for pf in parsed_files if known_build_for_par(pf) is None
    ]
    if unknown_build_files:
        listing = ", ".join(unknown_build_files)
        raise WGSExtractError(
            "Cannot determine the reference genome build for: "
            f"{listing}. Add a build header (for example, '# build 37' or "
            "'# build 38') or use files from a recognized chip revision so "
            "coordinates from different assemblies are never mixed."
        )

    # Reject mixed genome builds before merging coordinates.
    build_keys: dict[str, str] = {}
    for pf in parsed_files:
        bk = build_key(pf.build) or "hg19"
        build_keys.setdefault(bk, display_build(pf.build) or pf.build or "GRCh37")
    if len(build_keys) > 1:
        listing = ", ".join(
            f"{pf.filename} ({display_build(pf.build) or pf.build or 'Unknown'})"
            for pf in parsed_files
        )
        raise WGSExtractError(
            "Cannot merge microarray RAW files from different reference genome "
            f"builds: {listing}. Convert or select files on the same build first."
        )
    merged_build = next(iter(build_keys.values()))

    file_stats: list[MergeInputStats] = []
    classified_per_file: list[
        list[tuple[str, str, int, str, bool, bool, bool, str | None]]
    ] = []
    for idx, pf in enumerate(parsed_files, 1):
        st, rows = _inspect_file_meta(idx, pf)
        file_stats.append(st)
        classified_per_file.append(rows)

    karyotypes = {st.karyotype for st in file_stats if st.karyotype}
    karyotype_mismatch = len(karyotypes) > 1
    karyotype = next(iter(karyotypes)) if len(karyotypes) == 1 else None
    x_haploid_merge = (
        not karyotype_mismatch
        and any(st.x_haploid for st in file_stats)
        and karyotype != "Female (XX)"
    )

    par_encodings = {st.par_encoding for st in file_stats}
    par_reconciled = any(st.par_probes > 0 for st in file_stats) and (
        len(par_encodings) > 1
        or "lumped_in_x" in par_encodings
        or "mixed" in par_encodings
    )

    # Key sites by output chromosome (out_chrom, pos, is_indel) so explicit
    # chr 25/XY probes (including out-of-PAR boundary/XTR probes) always merge
    # with chr X probes at the same coordinate rather than emitting duplicates.
    called_sites: dict[tuple[str, int, bool], dict[int, _FileObs]] = {}
    nocall_sites: dict[tuple[str, int], list[str]] = {}
    multi_probe_groups: dict[tuple[str, int], list[set[str]]] = {}
    explicit_par_positions: set[int] = set()

    for idx, rows in enumerate(classified_per_file, 1):
        file_pos_rsids: dict[tuple[str, int], set[str]] = {}
        for (
            rsid,
            out_chrom,
            pos,
            allele,
            is_nocall,
            is_indel,
            explicit_par,
            quirk_allele,
        ) in rows:
            file_pos_rsids.setdefault((out_chrom, pos), set()).add(rsid)
            if explicit_par and out_chrom == "X":
                explicit_par_positions.add(pos)
            if is_nocall:
                nocall_sites.setdefault((out_chrom, pos), []).append(rsid)
                continue
            bucket_key = (out_chrom, pos, is_indel)
            by_file = called_sites.setdefault(bucket_key, {})
            existing = by_file.get(idx)
            if existing is None:
                by_file[idx] = _FileObs(idx, [rsid], [allele], [quirk_allele])
            else:
                existing.rsids.append(rsid)
                existing.alleles.append(allele)
                existing.quirk_alleles.append(quirk_allele)
        for coord, rset in file_pos_rsids.items():
            if len(rset) > 1:
                multi_probe_groups.setdefault(coord, []).append(rset)

    def _site_compare_chrom(out_chrom: str, pos: int) -> str:
        if out_chrom == "X" and (
            pos in explicit_par_positions or is_x_par("X", pos, merged_build) is True
        ):
            return "XY"
        return out_chrom

    per_chrom: dict[str, _ChromAccum] = {}
    unique_calls_by_file: Counter[int] = Counter()
    contributed_by_file: Counter[int] = Counter()
    conflicts_by_file: Counter[int] = Counter()

    merged_rows: list[MergedRow] = []
    conflict_records: list[ConflictRecord] = []
    called_snv_rsids: dict[tuple[str, int], set[str]] = {}
    called_indel_rsids: dict[tuple[str, int], set[str]] = {}

    total_called = 0
    total_nocall = 0
    single_file_called = 0
    multi_file_agreed = 0
    total_conflicts = 0
    conflicts_resolved_called = 0
    strand_normalized = 0

    for (out_chrom, pos, is_indel), by_file in called_sites.items():
        obs_list = [by_file[i] for i in sorted(by_file)]
        all_rsids = [rid for o in obs_list for rid in o.rsids]
        target_rsids = called_indel_rsids if is_indel else called_snv_rsids
        target_rsids.setdefault((out_chrom, pos), set()).update(all_rsids)
        compare_chrom = _site_compare_chrom(out_chrom, pos)
        rsid = _pick_rsid(all_rsids, out_chrom, pos)
        source_rsids = tuple(
            dict.fromkeys(
                r.strip() for r in all_rsids if r.strip() and r.strip() != "."
            )
        )
        is_hap = compare_chrom in ("Y", "MT") or (
            compare_chrom == "X" and x_haploid_merge
        )

        resolved_gt, is_conflict, used_quirk, note, file_calls = _resolve_site(
            obs_list,
            is_indel=is_indel,
            is_haploid=is_hap,
            conflict_policy=conflict,
        )
        if used_quirk:
            strand_normalized += 1

        acc = per_chrom.setdefault(compare_chrom, _ChromAccum())
        acc.total += 1
        if is_conflict:
            total_conflicts += 1
            acc.conflicts += 1
            for f_idx, _ in file_calls:
                conflicts_by_file[f_idx] += 1
            conflict_records.append(
                ConflictRecord(rsid, compare_chrom, pos, file_calls, resolved_gt, note)
            )
            if resolved_gt != "--":
                total_called += 1
                acc.called += 1
                conflicts_resolved_called += 1
                for f_idx, f_gt in file_calls:
                    if f_gt == resolved_gt:
                        contributed_by_file[f_idx] += 1
            else:
                total_nocall += 1
                acc.nocall += 1
        else:
            total_called += 1
            acc.called += 1
            if len(obs_list) == 1:
                single_file_called += 1
                acc.single_file += 1
                unique_calls_by_file[obs_list[0].file_index] += 1
                contributed_by_file[obs_list[0].file_index] += 1
            else:
                multi_file_agreed += 1
                acc.agreed += 1
                for obs in obs_list:
                    contributed_by_file[obs.file_index] += 1

        merged_rows.append(
            MergedRow(
                rsid,
                out_chrom,
                pos,
                resolved_gt,
                is_indel,
                compare_chrom == "XY",
                source_rsids,
            )
        )

    # Preserve positions that were no-calls across every file that contained them,
    # as well as distinct secondary/InDel no-call probes that co-occurred with a
    # called SNV at the same coordinate within the same input file.
    for (out_chrom, pos), rsids in nocall_sites.items():
        coord = (out_chrom, pos)
        snv_rsids = called_snv_rsids.get(coord)
        indel_rsids = called_indel_rsids.get(coord)
        is_distinct_secondary = False
        if snv_rsids is not None:
            groups = multi_probe_groups.get(coord)
            if not groups:
                continue
            rsids = [
                rid
                for rid in rsids
                if rid not in snv_rsids
                and (indel_rsids is None or rid not in indel_rsids)
                and any(rid in g and bool(g & snv_rsids) for g in groups)
            ]
            if not rsids:
                continue
            is_distinct_secondary = True
        elif indel_rsids is not None:
            rsids = [rid for rid in rsids if rid not in indel_rsids]
            if not rsids:
                continue
        compare_chrom = _site_compare_chrom(out_chrom, pos)
        rsid = _pick_rsid(rsids, out_chrom, pos)
        nc_source_rsids = tuple(
            dict.fromkeys(r.strip() for r in rsids if r.strip() and r.strip() != ".")
        )
        acc = per_chrom.setdefault(compare_chrom, _ChromAccum())
        acc.total += 1
        acc.nocall += 1
        total_nocall += 1
        merged_rows.append(
            MergedRow(
                rsid,
                out_chrom,
                pos,
                "--",
                is_distinct_secondary,
                compare_chrom == "XY",
                nc_source_rsids,
            )
        )

    merged_rows.sort(key=_output_chrom_sort_key)
    conflict_records.sort(key=lambda r: (_chrom_sort_key(r.chrom), r.pos, r.rsid))

    chrom_rows = [
        ChromMergeStats(
            chrom,
            acc.total,
            acc.called,
            acc.nocall,
            acc.single_file,
            acc.agreed,
            acc.conflicts,
            "haploid"
            if chrom in ("Y", "MT") or (chrom == "X" and x_haploid_merge)
            else "diploid",
        )
        for chrom in sorted(per_chrom, key=_chrom_sort_key)
        for acc in (per_chrom[chrom],)
    ]

    final_inputs = tuple(
        replace(
            st,
            unique_calls=unique_calls_by_file[st.index],
            contributed_calls=contributed_by_file[st.index],
            conflicts_involved=conflicts_by_file[st.index],
        )
        for st in file_stats
    )

    summary = RawMergeSummary(
        merged_on=merged_on or datetime.now().strftime("%Y-%m-%d %H:%M"),
        build=merged_build,
        conflict_policy=conflict,
        karyotype=karyotype,
        karyotype_mismatch=karyotype_mismatch,
        par_reconciled=par_reconciled,
        inputs=final_inputs,
        total_snps=total_called + total_nocall,
        called_snps=total_called,
        nocall_snps=total_nocall,
        single_file_called=single_file_called,
        multi_file_agreed=multi_file_agreed,
        conflicts=total_conflicts,
        conflicts_resolved_called=conflicts_resolved_called,
        strand_normalized=strand_normalized,
        chromosomes=tuple(chrom_rows),
        conflict_records=tuple(conflict_records),
        x_haploid_merge=x_haploid_merge,
    )
    return summary, merged_rows

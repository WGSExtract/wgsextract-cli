"""Bounded reference expansion and definition-span evidence for PharmCAT."""

from __future__ import annotations

import re
import subprocess
from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from wgsextract_cli.core import reference_evidence as evidence
from wgsextract_cli.core import variant_confidence as vc
from wgsextract_cli.core.chromosomes import strip_chr_prefix
from wgsextract_cli.core.results import current_result, warn
from wgsextract_cli.core.sample_ploidy import (
    expected_chrx_ploidy,
    normalize_sex_label,
)
from wgsextract_cli.core.sample_types import is_sex
from wgsextract_cli.core.sex_inference import nonpar_interval
from wgsextract_cli.core.utils import WGSExtractError, popen, run_command
from wgsextract_cli.core.variant_files import (
    chromosome_rename_mapping,
    match_chromosome_name,
    vcf_chromosomes,
)

from .pharmcat_alignment import AlignmentPileup, Locus

_MAX_VCF_NONPAR_X_RECORDS = 200


@dataclass
class ReferenceObservations:
    """What the reference evidence says about
    PharmCAT's definition bases (in PharmCAT's contig names): each base's
    state (core/reference_evidence) and, where a reference record covers it,
    that record's ploidy and depth and genotype quality."""

    states: dict[tuple[str, int], evidence.State] = field(default_factory=dict)
    ploidy: dict[tuple[str, int], int] = field(default_factory=dict)
    depth: dict[tuple[str, int], float] = field(default_factory=dict)
    quality: dict[tuple[str, int], float] = field(default_factory=dict)


@dataclass
class EvidenceReport:
    source: str
    thresholds: dict[str, float]
    made_reference: int = 0
    missing_positions: list[dict[str, str | int]] = field(default_factory=list)

    def summary(self) -> dict[str, object]:
        return {
            "source": self.source,
            "thresholds": self.thresholds,
            "made_reference": self.made_reference,
            "left_missing": len(self.missing_positions),
        }

    def record(self, fields: list[str]) -> None:
        state = _info(fields[7])["PGX_STATE"]
        if state == "reference":
            self.made_reference += 1
        else:
            self.missing_positions.append(
                {
                    "chrom": fields[0],
                    "pos": int(fields[1]),
                    "ref": fields[3],
                    "state": state,
                }
            )


def gvcf_evidence(
    gvcf: str,
    loci: Iterable[tuple[str, int]],
    to_gvcf: Mapping[str, str],
    thresholds: vc.Thresholds,
    work: str,
    report: EvidenceReport | None,
) -> ReferenceObservations:
    """The gVCF's evidence at ``loci`` (PharmCAT names; ``to_gvcf`` renames
    them to the gVCF's)."""
    source = evidence.ReferenceEvidence(gvcf)
    if report is not None:
        if source.quality_model == evidence.GQ:
            report.thresholds["min_gq"] = thresholds.min_gq
        if source.provenance and source.provenance.min_mapping_quality is not None:
            report.thresholds["min_mapping_quality"] = (
                source.provenance.min_mapping_quality
            )
    back = {name: pharmcat for pharmcat, name in to_gvcf.items()}
    wanted = sorted(
        {(to_gvcf.get(c, c), p) for c, p in loci if to_gvcf.get(c, c) in source.lengths}
    )
    found = ReferenceObservations()
    if not wanted:
        return found
    for span in source.spans(thresholds, ((c, p, p) for c, p in wanted)):
        for pos in range(span.start, span.end + 1):
            found.states[(back.get(span.contig, span.contig), pos)] = span.state
    regions = Path(work, "gvcf_loci.tsv")
    regions.write_text(
        "".join(f"{c}\t{p}\t{p}\n" for c, p in wanted), encoding="utf-8", newline="\n"
    )
    records = run_command(
        ["bcftools", "query", "--allow-undef-tags", "-R", str(regions), "-f",
         "%CHROM\t%POS\t%INFO/END\t%REF\t[%GT\t%DP\t%MIN_DP\t%GQ]\n", gvcf],
        capture_output=True,
    ).stdout  # fmt: skip
    positions: dict[str, list[int]] = {}
    for chrom, pos in wanted:
        positions.setdefault(chrom, []).append(pos)
    for line in records.splitlines():
        chrom, start, end, ref, gt, dp, min_dp, gq = line.split("\t")
        alleles = re.split(r"[/|]", gt)
        if not all(a == "0" for a in alleles):
            continue
        first = int(start)
        last = int(end) if end.isdigit() else first + len(ref) - 1
        depths = [float(v) for v in (dp, min_dp) if _is_number(v)]
        # A block can span a chromosome: visit only the requested loci in it.
        inside = positions.get(chrom, [])
        for p in inside[bisect_left(inside, first) : bisect_right(inside, last)]:
            key = (back.get(chrom, chrom), p)
            prov_ploidy = (
                source.provenance.record_ploidy(chrom, p, p)
                if source.provenance is not None
                else None
            )
            found.ploidy[key] = prov_ploidy if prov_ploidy in (1, 2) else len(alleles)
            if depths:
                found.depth[key] = min([*depths, found.depth.get(key, min(depths))])
            if _is_number(gq):
                found.quality[key] = min(float(gq), found.quality.get(key, float(gq)))
    return found


def _is_number(value: str) -> bool:
    try:
        float(value)
    except ValueError:
        return False
    return True


def _info(text: str) -> dict[str, str]:
    return dict(item.partition("=")[::2] for item in text.split(";") if item != ".")


def _format(fields: list[str]) -> dict[str, str]:
    return dict(zip(fields[8].split(":"), fields[9].split(":"), strict=False))


def _reference_call(
    fields: list[str],
    thresholds: vc.Thresholds,
    mq_kind: str,
) -> vc.CallConfidence:
    result = vc.classify(
        alt=1,
        alleles=re.split(r"[/|]", _format(fields).get("GT", ".")),
        ref=fields[3],
        alt_allele=fields[4],
        filters=fields[6],
        info=_info(fields[7]),
        fmt=_format(fields),
        n_alts=len(fields[4].split(",")),
        thresholds=thresholds,
        reference=True,
        mq_kind=mq_kind,
    )
    assert result is not None
    return result


def _usable(call: vc.CallConfidence, *, require_depth_gq: bool = True) -> bool:
    if require_depth_gq:
        return (
            call.label != vc.LOW
            and call.depth is not None
            and call.genotype_quality is not None
        )
    return (
        "no_call" not in call.reasons
        and "filtered" not in call.reasons
        and (
            call.label != vc.LOW
            or set(call.reasons)
            <= {
                "no_call_metrics",
                "reference_metrics_unknown",
                "depth_unknown",
                "gq_unknown",
            }
        )
    )


def _worst_metrics(supporting: list[vc.CallConfidence]) -> list[str]:
    metrics = []
    for attr in ("depth", "genotype_quality"):
        values = [getattr(call, attr) for call in supporting]
        known = [v for v in values if v is not None]
        metrics.append(
            f"{min(known):g}" if known and len(known) == len(values) else "."
        )
    return metrics


def _support_reasons(supporting: list[vc.CallConfidence]) -> str:
    return "|".join(sorted({reason for call in supporting for reason in call.reasons}))


def _from_evidence(
    target: list[str],
    loci: list[tuple[str, int]],
    sequence: Mapping[tuple[str, int], str],
    found: ReferenceObservations,
) -> list[str]:
    """The record of a definition the input doesn't list: its
    reference where the classifier calls every base callable reference (with
    one ploidy), else a no-call whose PGX_STATE is the worst base's state."""
    worst = evidence.site_state(
        found.states.get(locus, evidence.State.NOT_ASSESSED) for locus in loci
    )
    ploidies = {found.ploidy.get(locus) for locus in loci}
    matches = "".join(sequence[locus] for locus in loci).upper() == target[3].upper()
    callable_reference = (
        worst is evidence.State.CALLABLE_REFERENCE
        and matches
        and len(ploidies) == 1
        and None not in ploidies
    )
    state = "reference" if callable_reference else worst.value
    if worst is evidence.State.CALLABLE_REFERENCE and not callable_reference:
        state = "overlap_conflict"
    depths = [found.depth.get(locus) for locus in loci]
    qualities = [found.quality.get(locus) for locus in loci]
    metrics = [
        f"{min(v for v in values if v is not None):g}"
        if values and None not in values
        else "."
        for values in (depths, qualities)
    ]
    known_ploidy = next(iter(ploidies)) if len(ploidies) == 1 else None
    ploidy = known_ploidy or 2
    gt = "/".join(("0" if callable_reference else ".") for _ in range(ploidy))
    return [
        target[0], target[1], ".", target[3], target[4], ".", "PASS",
        f"PGX_STATE={state}",
        "GT:DP:GQ", f"{gt}:{metrics[0]}:{metrics[1]}",
    ]  # fmt: skip


@dataclass
class _IndexedRecords:
    records: list[list[str]]
    observations: dict[Locus, list[int]]
    calls: dict[int, vc.CallConfidence]
    reference_records: set[int]


def _index_source_records(
    records: list[list[str]],
    regions: list[tuple[str, int, int]],
    thresholds: vc.Thresholds,
    header: list[str],
) -> tuple[_IndexedRecords, list[list[str]]]:
    observations: dict[tuple[str, int], list[int]] = {}
    calls: dict[int, vc.CallConfidence] = {}
    reference_records: set[int] = set()
    output: list[list[str]] = []
    for index, fields in enumerate(records):
        if "GT" not in fields[8].split(":"):
            fields[8], fields[9] = (
                ("GT", "./.")
                if fields[8] == "."
                else ("GT:" + fields[8], "./.:" + fields[9])
            )
        chrom, start = fields[0], int(fields[1])
        alleles = re.split(r"[/|]", _format(fields).get("GT", "."))
        structural = any(
            a.startswith("<") and a not in vc.SYMBOLIC_REFERENCE_ALTS
            for a in fields[4].split(",")
        )
        is_ref = not structural and all(a in {"0", "."} for a in alleles)
        symbolic = all(
            a in vc.SYMBOLIC_REFERENCE_ALTS or a == "." for a in fields[4].split(",")
        )
        end = int(_info(fields[7]).get("END", str(start + len(fields[3]) - 1)))
        if not symbolic and (not structural or all(a == "0" for a in alleles)):
            end = start + len(fields[3]) - 1
        calls[index] = _reference_call(
            fields, thresholds, vc.mapping_quality_kind(header)
        )
        for reg_chrom, reg_start, reg_end in regions:
            if chrom == reg_chrom:
                for pos in range(max(start, reg_start + 1), min(end, reg_end) + 1):
                    indices = observations.setdefault((chrom, pos), [])
                    if index not in indices:
                        indices.append(index)
        if is_ref or symbolic:
            reference_records.add(index)
        else:
            output.append(fields)
    return _IndexedRecords(records, observations, calls, reference_records), output


def _vcf_nonpar_x_sex(
    records: Sequence[list[str]],
    source_vcf: str | None,
    x_length: int | None,
) -> str | None:
    """Infer non-PAR chrX ploidy from unambiguous VCF genotypes.

    Returns ``'Male'`` when non-PAR chrX genotypes are exclusively haploid,
    ``'Female'`` when heterozygous diploid genotypes are observed without
    haploid calls, and ``None`` when absent, mixed, or homozygous-diploid only.
    """
    interval = nonpar_interval("X", x_length) if x_length is not None else None
    if interval is None:
        return None
    lo, hi = interval
    has_haploid = False
    has_diploid_het = False
    has_diploid_hom = False
    seen = 0

    def tally(gt: str) -> None:
        nonlocal has_haploid, has_diploid_het, has_diploid_hom, seen
        alleles = re.split(r"[/|]", gt)
        if not alleles or any(a == "." or not a for a in alleles):
            return
        seen += 1
        if len(alleles) == 1:
            has_haploid = True
        elif len(alleles) == 2:
            if alleles[0] != alleles[1]:
                has_diploid_het = True
            else:
                has_diploid_hom = True

    for fields in records:
        if strip_chr_prefix(fields[0]).upper() != "X":
            continue
        pos = int(fields[1])
        if lo <= pos <= hi:
            tally(_format(fields).get("GT", "."))

    if seen == 0 and source_vcf:
        vcf_x = match_chromosome_name("chrX", vcf_chromosomes(source_vcf))
        if vcf_x is not None:
            proc: subprocess.Popen[str] | None = None
            try:
                proc = popen(
                    [
                        "bcftools",
                        "query",
                        "-r",
                        f"{vcf_x}:{lo}-{hi}",
                        "-f",
                        "[%GT]\n",
                        source_vcf,
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                )
                assert proc.stdout is not None
                for line in proc.stdout:
                    tally(line.strip())
                    if seen >= _MAX_VCF_NONPAR_X_RECORDS or (
                        has_haploid and (has_diploid_het or has_diploid_hom)
                    ):
                        break
            except (OSError, subprocess.SubprocessError):
                pass
            finally:
                if proc is not None:
                    if proc.stdout is not None:
                        proc.stdout.close()
                    if proc.poll() is None:
                        proc.terminate()
                    proc.wait()

    if has_haploid and not has_diploid_het and not has_diploid_hom:
        return "Male"
    if has_diploid_het and not has_haploid:
        return "Female"
    return None


def _resolve_alignment_sex(
    alignment: AlignmentPileup,
    records: Sequence[list[str]],
    *,
    source_vcf: str | None,
    x_length: int | None,
    sex: str | None,
) -> str | None:
    """Resolve sample sex for sex-dependent chrX alignment evidence."""
    from wgsextract_cli.core.alignment.metrics import sample_sex_evidence
    from wgsextract_cli.core.sample_context import known

    if (explicit := normalize_sex_label(sex)) is not None:
        return explicit

    effective, observed, declared = sample_sex_evidence(
        alignment.path, None, reference=alignment.reference
    )
    resolved = normalize_sex_label(effective)
    if resolved is None and source_vcf is not None:
        fact = known("sex", source_vcf)
        if fact is not None and is_sex(fact.value):
            resolved = normalize_sex_label(fact.value)
    if resolved is None:
        resolved = _vcf_nonpar_x_sex(records, source_vcf, x_length)

    current_result().add_metrics(
        effective_sex=resolved or effective,
        declared_sex=declared,
        observed_sex=observed.sex,
        sex_method=observed.method,
        sex_confidence=observed.confidence,
    )
    return resolved


def _alignment_x_length(
    alignment: AlignmentPileup, chroms: Iterable[str]
) -> int | None:
    for chrom in chroms:
        if strip_chr_prefix(chrom).upper() == "X":
            matched = match_chromosome_name(chrom, alignment.lengths)
            if matched is not None:
                return alignment.lengths[matched]
    return None


def _external_reference_evidence(
    targets: list[list[str]],
    sequence: Mapping[Locus, str],
    observations: Mapping[Locus, list[int]],
    thresholds: vc.Thresholds,
    work: str,
    *,
    alignment: AlignmentPileup | None,
    gvcf: str | None,
    report: EvidenceReport | None,
    records: Sequence[list[str]] = (),
    source_vcf: str | None = None,
    sex: str | None = None,
) -> ReferenceObservations | None:
    absent_loci: set[Locus] = set()
    if alignment is not None or gvcf is not None:
        for target in targets:
            chrom, start, ref = target[0], int(target[1]), target[3]
            loci = [(chrom, pos) for pos in range(start, start + len(ref))]
            if all(locus in sequence and locus not in observations for locus in loci):
                absent_loci.update(loci)
    reference_evidence = None
    if alignment is not None:
        x_length = _alignment_x_length(alignment, {c for c, _ in absent_loci})
        needs_sex = any(
            expected_chrx_ploidy(chrom, pos, x_length, None) is None
            for chrom, pos in absent_loci
        )
        resolved_sex = (
            _resolve_alignment_sex(
                alignment,
                records,
                source_vcf=source_vcf,
                x_length=x_length,
                sex=sex,
            )
            if needs_sex
            else None
        )
        loci_ploidy: dict[Locus, int] = {}
        assessable_loci: set[Locus] = set()
        withheld_chrx = False
        for locus in absent_loci:
            chrom, pos = locus
            ploidy = expected_chrx_ploidy(chrom, pos, x_length, resolved_sex)
            if ploidy is None:
                withheld_chrx = True
            else:
                assessable_loci.add(locus)
                loci_ploidy[locus] = ploidy
        if withheld_chrx:
            warn(
                "pgx_chrx_sex_unknown",
                "Sample sex could not be determined for non-PAR chrX; withholding "
                "chrX reference evidence rather than assuming diploid ploidy. "
                "Declare sex with `wgsextract sample set --input FILE --sex Male|Female`.",
            )
        pileup = alignment.collect(
            assessable_loci, sequence, thresholds, work, loci_ploidy=loci_ploidy
        )
        reference_evidence = ReferenceObservations(
            states={locus: state for locus, (state, _) in pileup.items()},
            ploidy={locus: loci_ploidy[locus] for locus in pileup},
            depth={locus: depth for locus, (_, depth) in pileup.items()},
        )
    elif gvcf is not None:
        pharmcat_chroms = sorted({chrom for chrom, _ in absent_loci})
        reference_evidence = gvcf_evidence(
            gvcf,
            absent_loci,
            dict(chromosome_rename_mapping(pharmcat_chroms, vcf_chromosomes(gvcf))),
            thresholds,
            work,
            report,
        )
    return reference_evidence


def _project_reference_records(
    indexed: _IndexedRecords,
    sequence: Mapping[Locus, str],
    *,
    require_depth_gq: bool = True,
) -> Iterator[list[str]]:
    records, calls = indexed.records, indexed.calls
    reference_records, observations = indexed.reference_records, indexed.observations
    for locus, indices in observations.items():
        refs = [index for index in indices if index in reference_records]
        if not refs:
            continue
        fields = records[refs[0]].copy()
        fields[1], fields[3], fields[4] = str(locus[1]), sequence[locus], "."
        info = _info(fields[7])
        info.pop("END", None)
        call = calls[refs[0]]
        state = (
            "reference"
            if _usable(call, require_depth_gq=require_depth_gq)
            else "low_quality_reference"
        )
        if "no_call" in call.reasons:
            state = "explicit_no_call"
        if len(indices) != 1:
            state = "overlap_conflict"
            info["reference_overlap"] = ""
            supporting = [calls[index] for index in indices]
            metrics = _worst_metrics(supporting)
            ploidies = {
                len(re.split(r"[/|]", _format(records[index]).get("GT", ".")))
                for index in indices
            }
            genotype = (
                _format(fields).get("GT", "./.")
                if len(ploidies) == 1
                and all("no_call" not in c.reasons for c in supporting)
                else "./."
            )
            fields[8], fields[9] = "GT:DP:GQ", f"{genotype}:{metrics[0]}:{metrics[1]}"
            info["PGX_REASONS"] = _support_reasons(supporting)
        info["PGX_STATE"] = state
        fields[7] = ";".join(k + ("=" + v if v else "") for k, v in info.items())
        yield fields


def _fill_definition_records(
    output: list[list[str]],
    targets: list[list[str]],
    indexed: _IndexedRecords,
    sequence: Mapping[Locus, str],
    reference_evidence: ReferenceObservations | None,
    report: EvidenceReport | None,
    *,
    require_depth_gq: bool = True,
) -> None:
    records, calls = indexed.records, indexed.calls
    reference_records, observations = indexed.reference_records, indexed.observations
    existing = {(f[0], int(f[1]), f[3].upper()) for f in output}
    for target in targets:
        chrom, start, ref = target[0], int(target[1]), target[3]
        if (chrom, start, ref.upper()) in existing:
            continue
        loci = [(chrom, pos) for pos in range(start, start + len(ref))]
        if not all(locus in sequence for locus in loci):
            continue
        span_indices = {
            index for locus in loci for index in observations.get(locus, [])
        }
        if not span_indices and reference_evidence is not None:
            fields = _from_evidence(target, loci, sequence, reference_evidence)
            if report is not None:
                report.record(fields)
            output.append(fields)
            existing.add((chrom, start, ref))
            continue
        supporting = [calls[index] for index in span_indices if index in calls]
        gap = any(not observations.get(locus) for locus in loci)
        conflict = any(len(observations.get(locus, [])) > 1 for locus in loci) or any(
            index not in reference_records for index in span_indices
        )
        ploidies = {
            len(re.split(r"[/|]", _format(records[index]).get("GT", ".")))
            for index in span_indices
        }
        matches = "".join(sequence[locus] for locus in loci).upper() == ref.upper()
        usable = (
            not gap
            and not conflict
            and matches
            and len(ploidies) == 1
            and all(
                _usable(call, require_depth_gq=require_depth_gq) for call in supporting
            )
        )
        state = (
            "reference"
            if usable
            else (
                "absent"
                if not span_indices
                else "reference_gap"
                if gap
                else "overlap_conflict"
                if conflict or not matches or len(ploidies) != 1
                else "explicit_no_call"
                if any("no_call" in c.reasons for c in supporting)
                else "low_quality_reference"
            )
        )
        # Never hide one unknown metric behind another block's known value.
        metrics = _worst_metrics(supporting)
        observed_reference = (
            not gap
            and not conflict
            and matches
            and len(ploidies) == 1
            and all("no_call" not in call.reasons for call in supporting)
        )
        gt = (
            "/".join("0" for _ in range(next(iter(ploidies))))
            if observed_reference
            else "/".join("." for _ in range(next(iter(ploidies))))
            if len(ploidies) == 1
            else "./."
        )
        span_info = f"PGX_STATE={state}"
        supporting_reasons = _support_reasons(supporting)
        if supporting_reasons:
            span_info += ";PGX_REASONS=" + supporting_reasons
        if gap:
            span_info += ";reference_gap"
        if conflict or not matches or len(ploidies) > 1:
            span_info += ";reference_overlap"
        output.append(
            [
                chrom,
                str(start),
                ".",
                ref,
                target[4],
                ".",
                "PASS",
                span_info,
                "GT:DP:GQ",
                f"{gt}:{metrics[0]}:{metrics[1]}",
            ]
        )
        existing.add((chrom, start, ref))


def _write_evidence_vcfs(
    work: str,
    header: list[str],
    output: list[list[str]],
    definition_loci: set[Locus],
) -> str:
    extra = [
        '##INFO=<ID=PGX_STATE,Number=1,Type=String,Description="Reference evidence state">',
        '##INFO=<ID=PGX_REASONS,Number=1,Type=String,Description="Worst supporting reference reasons">',
        '##INFO=<ID=reference_gap,Number=0,Type=Flag,Description="Incomplete reference span">',
        '##INFO=<ID=reference_overlap,Number=0,Type=Flag,Description="Conflicting reference span">',
    ]
    if not any(line.startswith("##FORMAT=<ID=GT,") for line in header):
        extra.append('##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">')
    for metric in ("DP", "GQ"):
        if not any(line.startswith(f"##FORMAT=<ID={metric},") for line in header):
            extra.append(
                f'##FORMAT=<ID={metric},Number=1,Type=Float,Description="Worst supporting quality">'
            )
    order = {
        line.split("ID=", 1)[1].split(",", 1)[0].split(">", 1)[0]: i
        for i, line in enumerate(header)
        if line.startswith("##contig=")
    }
    for chrom in sorted({f[0] for f in output} - order.keys()):
        extra.append(f"##contig=<ID={chrom}>")
        order[chrom] = len(header) + len(extra)
    output.sort(key=lambda f: (order.get(f[0], len(order)), int(f[1]), len(f[3])))
    for name, mask in (("evidence.vcf", False), ("expanded.vcf", True)):
        with Path(work, name).open("w", encoding="utf-8", newline="\n") as stream:
            stream.write("\n".join([*header[:-1], *extra, header[-1]]) + "\n")
            for original in output:
                fields = original.copy()
                record_state = _info(fields[7]).get("PGX_STATE")
                if (
                    not mask
                    and record_state is not None
                    and (fields[0], int(fields[1])) not in definition_loci
                ):
                    continue
                if mask and record_state == "absent":
                    continue
                if mask and record_state and record_state != "reference":
                    fmt = fields[9].split(":")
                    gt_index = fields[8].split(":").index("GT")
                    ploidy = len(re.split(r"[/|]", fmt[gt_index]))
                    fmt[gt_index] = "/".join("." for _ in range(ploidy))
                    fields[9] = ":".join(fmt)
                stream.write("\t".join(fields) + "\n")
    return str(Path(work, "expanded.vcf"))


def expand(
    source: str,
    directory: str,
    reference: str,
    work: str,
    regions: list[tuple[str, int, int]],
    thresholds: vc.Thresholds,
    gvcf: str | None = None,
    *,
    alignment: AlignmentPileup | None = None,
    report: EvidenceReport | None = None,
    require_depth_gq: bool = True,
    source_vcf: str | None = None,
    sex: str | None = None,
) -> str:
    """Keep original support in evidence.vcf; mask unsupported reference in expanded.vcf.

    Expand only intersections with gene regions, not whole input blocks. Definition
    REF spans need exactly one reference observation at every base, a consistent
    ploidy, and known depth/GQ meeting the minimum across the entire span.
    With ``gvcf`` (the caller's gVCF beside a variant-only input), a definition the input has no record at takes the gVCF's states:
    reference only where every base of its span is callable reference.
    """
    definitions = next(
        (
            p
            for suffix in (".vcf.bgz", ".vcf.gz", ".vcf")
            if (p := Path(directory, "pharmcat_positions" + suffix)).is_file()
        ),
        None,
    )
    if definitions is None:
        raise WGSExtractError(
            f"PharmCAT definitions missing from {directory}: pharmcat_positions.vcf.bgz"
        )
    text = run_command(["bcftools", "view", source], capture_output=True).stdout
    header = [
        line
        for line in text.splitlines()
        if line.startswith("#") and not line.startswith("##GVCFBlock")
    ]
    columns = header[-1].split("\t")
    if len(columns) != 10:
        raise WGSExtractError("PharmCAT requires a single-sample VCF.")
    records = [
        line.split("\t") for line in text.splitlines() if not line.startswith("#")
    ]
    targets = [
        line.split("\t")
        for line in run_command(
            ["bcftools", "view", "-H", str(definitions)], capture_output=True
        ).stdout.splitlines()
    ]
    definition_loci = {
        (target[0], pos)
        for target in targets
        for pos in range(int(target[1]), int(target[1]) + len(target[3]))
    }
    sequence: dict[tuple[str, int], str] = {}
    for chrom, start, end in regions:
        fasta = run_command(
            ["samtools", "faidx", reference, f"{chrom}:{start + 1}-{end}"],
            capture_output=True,
        ).stdout
        bases = "".join(fasta.splitlines()[1:])
        sequence.update(((chrom, start + i + 1), base) for i, base in enumerate(bases))
    indexed, output = _index_source_records(records, regions, thresholds, header)
    reference_evidence = _external_reference_evidence(
        targets,
        sequence,
        indexed.observations,
        thresholds,
        work,
        alignment=alignment,
        gvcf=gvcf,
        report=report,
        records=records,
        source_vcf=source_vcf,
        sex=sex,
    )
    output.extend(
        _project_reference_records(indexed, sequence, require_depth_gq=require_depth_gq)
    )
    _fill_definition_records(
        output,
        targets,
        indexed,
        sequence,
        reference_evidence,
        report,
        require_depth_gq=require_depth_gq,
    )
    return _write_evidence_vcfs(work, header, output, definition_loci)

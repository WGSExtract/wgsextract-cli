"""Export HIrisPlex-S allele counts, without running or contacting the calculator."""

from __future__ import annotations

import csv
import io
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import NamedTuple

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.extract import HirisPlexParams
from wgsextract_cli.core import ultima
from wgsextract_cli.core.alignment.metadata import get_bam_header, read_group_samples
from wgsextract_cli.core.atomic_output import atomic_write
from wgsextract_cli.core.builds import (
    build_from_chr1_length,
    canonical_build,
    display_build,
)
from wgsextract_cli.core.calling_reference import validate_calling_reference
from wgsextract_cli.core.chromosomes import match_chromosome_name, strip_chr_prefix
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.dependency_checks import verify_dependencies
from wgsextract_cli.core.hirisplex_panel import PANEL, Marker
from wgsextract_cli.core.microarray.quality import MicroarrayQuality
from wgsextract_cli.core.microarray.raw_parse import (
    normalize_strand_for_ref,
    parse_raw_file,
    raw_stem,
)
from wgsextract_cli.core.raw.reader import DiploidFastaReader, is_dfasta_path
from wgsextract_cli.core.ref_library.assets import input_stem, read_fai_lengths
from wgsextract_cli.core.ref_library.resolver import header_contig_lengths
from wgsextract_cli.core.results import current_result, human_output
from wgsextract_cli.core.temp_directory import scratch_parent
from wgsextract_cli.core.utils import UsageError, run_command, run_pipeline
from wgsextract_cli.core.variant_files import (
    calculate_bam_md5,
    is_vcf_path,
    resolve_reference,
    vcf_index_chromosomes,
    verify_paths_exist,
)
from wgsextract_cli.core.variant_index_paths import variant_index_candidates
from wgsextract_cli.core.variant_sample import subset_vcf_sample
from wgsextract_cli.core.vcf_headers import AssemblyEvidence
from wgsextract_cli.core.vcf_samples import header_samples, vcf_sample_index

from ._microarray.vcf import MPILEUP_ARGS, targeted_genotype_pipeline
from .health.common import require_index

CALCULATOR_URL = "https://hirisplex.erasmusmc.nl/"
DISCLOSURE = (
    "This CSV is for Erasmus MC's third-party HIrisPlex-S calculator. "
    "WGS Extract makes no prediction and sends nothing. "
    "If you upload the CSV, you send these genotypes to Erasmus MC."
)


class Call(NamedTuple):
    dosage: int | None
    low_coverage: bool = False


_MISSING = Call(None)
_LOW_COVERAGE = Call(None, True)


def _choose_build(params: HirisPlexParams, detected: str | None) -> str:
    requested = canonical_build(params.build, exact=True)
    if requested and detected and requested != detected:
        raise UsageError(
            f"--build {params.build} conflicts with input assembly {display_build(detected)}."
        )
    build = requested or detected
    if build not in {"hg19", "hg38", "t2t"}:
        raise UsageError(
            "Cannot determine a supported assembly; pass --build GRCh37, GRCh38 or CHM13v2.0."
        )
    return build


def _dosage(marker: Marker, alleles: tuple[str, ...]) -> Call:
    if len(alleles) != 2 or not set(alleles) <= {marker.counted, marker.other}:
        return _MISSING
    return Call(alleles.count(marker.counted))


def _consensus(calls: Iterable[Call]) -> Call:
    distinct = set(calls)
    if len(distinct) == 1:
        return distinct.pop()
    return _LOW_COVERAGE if distinct == {_MISSING, _LOW_COVERAGE} else _MISSING


def _microarray_calls(
    params: HirisPlexParams, path: Path
) -> tuple[str, dict[str, Call]]:
    parsed = parse_raw_file(path)
    confident = parsed.build_source in {"detected revision", "file header"}
    detected = canonical_build(parsed.build)
    if confident and detected is None:
        raise UsageError(
            f"HIrisPlex-S does not support microarray build {parsed.build}."
        )
    build = _choose_build(params, detected if confident or not params.build else None)
    if not confident and params.build is None:
        current_result().warn(
            "hirisplex_assumed_build",
            f"Microarray build: {parsed.build} ({parsed.build_source}). Check it or pass --build.",
        )
    by_id = {marker.rsid: marker for marker in PANEL if not marker.is_insertion}
    calls: dict[str, list[Call]] = {}
    for rsid, _, chrom, pos, genotype in parsed.rows:
        marker = by_id.get(rsid)
        if marker is not None and (chrom, pos) == (
            marker.chrom,
            marker.position(build),
        ):
            forward = normalize_strand_for_ref(
                genotype, parsed.strand_quirks.get((rsid, chrom, pos))
            )
            calls.setdefault(rsid, []).append(_dosage(marker, tuple(forward)))
    return build, {rsid: _consensus(values) for rsid, values in calls.items()}


def _dfasta_calls(params: HirisPlexParams, path: Path) -> tuple[str, dict[str, Call]]:
    with DiploidFastaReader(path) as reader:
        build = _choose_build(params, reader.build)
        sites = reader.fetch_sites(
            [
                (m.chrom, m.position(build) + offset)
                for m in PANEL
                for offset in range(len(m.reference(build)))
            ]
        )
    calls = {}
    for marker in PANEL:
        pos = marker.position(build)
        call = sites.get((marker.chrom, pos))
        if not marker.is_insertion:
            if call is not None and not call.has_insertion:
                calls[marker.rsid] = _dosage(marker, call.alleles)
            continue
        insertion = Call(0)
        for offset, base in enumerate(marker.reference(build)):
            call = sites.get((marker.chrom, pos + offset))
            if call is None or call.alleles != (base, base):
                insertion = _MISSING
                break
            if call.has_insertion:
                inserted = call.insertion
                if (
                    insertion != Call(0)
                    or offset == len(marker.reference(build)) - 1
                    or inserted is None
                ):
                    insertion = _MISSING
                    break
                alleles: tuple[str, ...] = inserted.alleles or ()
                if anchors := inserted.anchor_alleles:
                    alleles = tuple(
                        allele[1:] for allele in anchors if allele[0] == base
                    )
                insertion = _dosage(marker, alleles)
                if not insertion.dosage:
                    insertion = _MISSING
                    break
        calls[marker.rsid] = insertion
    return build, calls


def _write_targets(path: Path, build: str, contigs: Iterable[str]) -> bool:
    names = list(contigs)
    order = {chrom: i for i, chrom in enumerate(names)}
    intervals: list[tuple[str, int, int]] = []
    for marker in PANEL:
        pos = marker.position(build)
        candidates = (
            [matched] if (matched := match_chromosome_name(marker.chrom, order)) else []
        )
        if not names:
            # A headerless dictionary is allowed in a plain VCF. The subset
            # reader supplies observed contig names when it repairs the header.
            candidates = [marker.chrom, f"chr{marker.chrom}"]
        intervals.extend(
            (chrom, pos, pos + len(marker.reference(build)) - 1) for chrom in candidates
        )
    path.write_text(
        "".join(
            f"{chrom}\t{start}\t{end}\n"
            for chrom, start, end in sorted(
                intervals, key=lambda row: (order.get(row[0], 0), row)
            )
        ),
        encoding="utf-8",
        newline="\n",
    )
    return bool(intervals)


class Record(NamedTuple):
    pos: int
    ref: str
    alts: tuple[str, ...]
    sample: dict[str, str]
    record_filter: str

    def genotype(self) -> tuple[str, ...]:
        alleles = (self.ref, *self.alts)
        gt = self.sample.get("GT", "").replace("|", "/").split("/")
        if len(gt) != 2 or any(
            not index.isdecimal() or int(index) >= len(alleles) for index in gt
        ):
            return ()
        return tuple(alleles[int(index)] for index in gt)

    def rejection(self, min_dp: int, *, require_depth: bool) -> Call | None:
        depth = self.sample.get("DP", ".")
        threshold = min_dp if require_depth or depth != "." else 0
        reason = MicroarrayQuality(min_dp=threshold, min_gq=0).rejection(
            depth, ".", self.record_filter
        )
        if reason == "low_dp":
            return _LOW_COVERAGE
        return _MISSING if reason else None


def _insertion_dosage(
    marker: Marker,
    pos: int,
    context: str,
    records: list[Record],
    min_dp: int,
    require_depth: bool,
) -> Call:
    # Compare the resulting local sequence, so C>CA and either A>AA in
    # the same run represent the same insertion. Other indels are no-calls.
    variants = []
    points: dict[int, list[Call]] = {}
    for record in records:
        offset = record.pos - pos
        if not 0 <= offset < len(context):
            return _MISSING
        suffix = offset + len(record.ref)
        if context[offset:suffix] != record.ref:
            return _MISSING
        called = record.genotype()
        rejection = record.rejection(min_dp, require_depth=require_depth)
        if len(record.ref) == 1 and not any(
            alt.isalpha() and len(alt) > 1 for alt in record.alts
        ):
            points.setdefault(offset, []).append(
                rejection
                or (Call(0) if called == (record.ref, record.ref) else _MISSING)
            )
        else:
            states = tuple(
                context[:offset] + allele + context[suffix:] for allele in called
            )
            inserted = context[0] + marker.counted + context[1:]
            variants.append(
                rejection
                or (
                    Call(states.count(inserted))
                    if len(states) == 2 and set(states) <= {context, inserted}
                    else _MISSING
                )
            )
    point_calls = [_consensus(points.get(offset, ())) for offset in range(len(context))]
    if variants:
        # bcftools emits the SNP and insertion records separately at the anchor.
        # A non-reference called base in the context still invalidates it.
        if any(_MISSING in values for values in points.values()):
            return _MISSING
        return _consensus(variants)
    if len(points) == len(context) and all(call == Call(0) for call in point_calls):
        return Call(0)
    return _LOW_COVERAGE if _LOW_COVERAGE in point_calls else _MISSING


def _read_calls(
    path: Path, build: str, min_dp: int, *, require_depth: bool = False
) -> dict[str, Call]:
    records: dict[str, list[Record]] = {}
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            if line.startswith("#CHROM") and len(line.rstrip().split("\t")) != 10:
                raise UsageError("HIrisPlex-S requires exactly one sample.")
            if line.startswith("#"):
                continue
            chrom, start, _, ref, alt, _, record_filter, _, fmt, value = (
                line.rstrip().split("\t")
            )
            records.setdefault(strip_chr_prefix(chrom), []).append(
                Record(
                    int(start),
                    ref.upper(),
                    tuple(alt.upper().split(",")),
                    dict(zip(fmt.split(":"), value.split(":"), strict=False)),
                    record_filter,
                )
            )
    calls = {}
    for marker in PANEL:
        pos, ref = marker.position(build), marker.reference(build)
        overlapping = [
            r
            for r in records.get(marker.chrom, ())
            if r.pos < pos + len(ref) and r.pos + len(r.ref) > pos
        ]
        if marker.is_insertion:
            call = _insertion_dosage(
                marker, pos, ref, overlapping, min_dp, require_depth
            )
        else:
            call = _consensus(
                (
                    record.rejection(min_dp, require_depth=require_depth)
                    or _dosage(marker, record.genotype())
                )
                if (record.pos, record.ref) == (pos, ref)
                else _MISSING
                for record in overlapping
            )
        calls[marker.rsid] = call
    return calls


def _indexed_contigs(path: Path) -> list[str]:
    if contigs := vcf_index_chromosomes(path):
        return contigs
    # Older tabix indexes can seek even without the per-contig record
    # counts required by `bcftools index -s`.
    if not any(index.is_file() for index in variant_index_candidates(path)):
        return []
    if tabix := get_tool_path("tabix"):
        result = run_command([tabix, "-l", path], capture_output=True, check=False)
        if not result.returncode:
            return result.stdout.splitlines()
    return []


def _vcf_calls(
    params: HirisPlexParams, path: Path, work: Path
) -> tuple[str, dict[str, Call]]:
    verify_dependencies(["bcftools"])
    header = run_command(["bcftools", "view", "-h", path], capture_output=True).stdout
    evidence = AssemblyEvidence.from_vcf(header, "Input VCF")
    build = _choose_build(params, evidence.build)
    names = header_samples(header)
    sample = names[vcf_sample_index(names, params.sample, path=path)]
    indexed_contigs = _indexed_contigs(path)
    targets = work / "targets.tsv"
    selected_contigs = indexed_contigs or [c.name for c in evidence.contigs]
    if not _write_targets(targets, build, selected_contigs):
        return build, {}

    def selection(repaired_contigs: list[str] | None) -> list[str]:
        if repaired_contigs is not None:
            _write_targets(targets, build, repaired_contigs)
        if indexed_contigs and repaired_contigs is None:
            return ["--regions-file", str(targets), "--regions-overlap", "1"]
        return ["--targets-file", str(targets), "--targets-overlap", "1"]

    subset = work / "sites.vcf"
    subset_vcf_sample(
        path,
        sample,
        subset,
        selection=selection,
        output_type="-Ov",
        trim_alt_alleles=False,
    )
    return build, _read_calls(subset, build, params.min_dp)


def _alignment_calls(
    params: HirisPlexParams, path: Path, work: Path
) -> tuple[str, dict[str, Call]]:
    verify_dependencies(["samtools", "bcftools"])
    require_index(str(path))
    header = get_bam_header(path)
    if len(read_group_samples(header)) > 1:
        raise UsageError("HIrisPlex-S requires a BAM/CRAM with only one sample.")
    lengths = header_contig_lengths(header)
    fasta = resolve_reference(params.ref, calculate_bam_md5(path, header=header), path)
    if not fasta or not Path(fasta).is_file() or not read_fai_lengths(fasta):
        raise UsageError(
            "Pass the matching local reference FASTA with --ref; it needs a .fai index."
        )
    reference_build = validate_calling_reference(str(path), fasta)
    build = _choose_build(params, build_from_chr1_length(lengths) or reference_build)
    current_result().add_input(fasta, "reference")
    targets = work / "targets.tsv"
    if not _write_targets(targets, build, lengths):
        return build, {}
    vcf = work / "calls.vcf"
    mpileup_args = [
        *ultima.bcftools_options(str(path))[0],
        *MPILEUP_ARGS,
        "-a",
        "FORMAT/DP",
    ]
    run_pipeline(
        targeted_genotype_pipeline(
            str(path),
            fasta,
            ["-R", str(targets)],
            mpileup_args,
            ["--ploidy", "2"],
            ["-Ov", "-o", str(vcf)],
            include_indels=True,
        ),
        description="Call HIrisPlex-S genotypes at target sites",
        stderr_dir=work,
        fail_fast=True,
    )
    return build, _read_calls(vcf, build, params.min_dp, require_depth=True)


def run_hirisplex(params: HirisPlexParams) -> None:
    path = params.input.expanduser().absolute()
    verify_paths_exist({"--input": path})
    is_variant = is_vcf_path(path)
    is_alignment = path.suffix.lower() in {".bam", ".cram"}
    is_dfasta = is_dfasta_path(path)
    if params.sample is not None and not is_variant:
        raise UsageError("--sample can only be used with a VCF/BCF.")
    outdir = params.output_folder()
    outdir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        dir=scratch_parent(outdir), prefix="hirisplex_"
    ) as directory:
        work = Path(directory)
        if is_variant:
            build, calls = _vcf_calls(params, path, work)
        elif is_alignment:
            build, calls = _alignment_calls(params, path, work)
        elif is_dfasta:
            build, calls = _dfasta_calls(params, path)
        else:
            build, calls = _microarray_calls(params, path)

    values: list[int | str] = []
    missing: list[str] = []
    low_coverage: list[str] = []
    for marker in PANEL:
        call = calls.get(marker.rsid, _MISSING)
        if call.dosage is None:
            (low_coverage if call.low_coverage else missing).append(marker.rsid)
        values.append("NA" if call.dosage is None else call.dosage)
    stem = (
        input_stem(path) if is_variant or is_alignment or is_dfasta else raw_stem(path)
    )
    destination = outdir / f"{stem}_hirisplex-s.csv"
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["sampleid", *(m.column for m in PANEL)])
    writer.writerow(["sample", *values])
    atomic_write(destination, output.getvalue().encode("ascii"))

    called = len(PANEL) - len(missing) - len(low_coverage)
    result = current_result()
    result.add_output(destination, "hirisplex_s_csv", kind="csv")
    result.add_metrics(
        build=display_build(build), called_markers=called, total_markers=len(PANEL)
    )
    result.set_details(
        {
            "missing_markers": missing,
            "low_coverage_markers": low_coverage,
            "calculator_url": CALCULATOR_URL,
            "disclosure": DISCLOSURE,
        }
    )
    human_output(DISCLOSURE)
    human_output(f"Calculator: {CALCULATOR_URL}")
    human_output(
        f"Exported {called} of {len(PANEL)} markers ({display_build(build)}): {destination}"
    )
    human_output(f"Missing/unusable: {', '.join(missing) or 'none'}")
    human_output(
        f"Low coverage (<{params.min_dp}): {', '.join(low_coverage) or 'none'}"
    )


run = cli_handler(HirisPlexParams, run_hirisplex)

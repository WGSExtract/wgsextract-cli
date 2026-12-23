"""Export HIrisPlex-S allele counts, without running or contacting the calculator."""

from __future__ import annotations

import csv
import io
import re
import tempfile
from collections.abc import Iterable
from contextlib import ExitStack
from pathlib import Path
from typing import NamedTuple

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.report import HirisPlexParams
from wgsextract_cli.commands.health.common import require_index
from wgsextract_cli.commands.microarray.vcf import targeted_genotype_pipeline
from wgsextract_cli.core import ultima
from wgsextract_cli.core.alignment.metadata import get_bam_header, read_group_samples
from wgsextract_cli.core.atomic_output import atomic_write
from wgsextract_cli.core.builds import (
    build_from_chr1_length,
    canonical_build,
    display_build,
)
from wgsextract_cli.core.calling_reference import validate_calling_reference
from wgsextract_cli.core.chromosomes import (
    accession_builds,
    chromosome_accessions,
    chromosome_aliases,
    match_chromosome_name,
    strip_chr_prefix,
)
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.dependency_checks import verify_dependencies
from wgsextract_cli.core.hirisplex_panel import PANEL, Marker
from wgsextract_cli.core.microarray.chm13_indels import likelihood_gq
from wgsextract_cli.core.microarray.quality import MicroarrayQuality
from wgsextract_cli.core.microarray.raw_parse import (
    is_forward_strand_raw,
    normalize_genotype,
    normalize_strand_for_ref,
    parse_raw_file,
    raw_stem,
)
from wgsextract_cli.core.raw.consensus_codes import decode_insertion_seq
from wgsextract_cli.core.raw.reader import ConsensusFastaReader, is_cfasta_path
from wgsextract_cli.core.ref_library.assets import input_stem, read_fai_lengths
from wgsextract_cli.core.ref_library.resolver import header_contig_lengths
from wgsextract_cli.core.reference_evidence_records import reference_depth
from wgsextract_cli.core.results import current_result, human_output
from wgsextract_cli.core.temp_directory import scratch_parent
from wgsextract_cli.core.utils import UsageError, run_command, run_pipeline
from wgsextract_cli.core.variant_confidence import SYMBOLIC_REFERENCE_ALTS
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
from wgsextract_cli.core.working_copies import working_alignment_slice
from wgsextract_cli.policy import load_default_policy

_POLICY = load_default_policy()
CALCULATOR_URL = _POLICY.network_links.external_tools.hirisplex_calculator_url
DISCLOSURE = _POLICY.resolved_texts[
    _POLICY.network_links.external_tools.hirisplex_disclosure_key
]
_ALIGNMENT_DEPTH_CAP = 250
_ALIGNMENT_MIN_GQ = 20
_ALIGNMENT_MIN_MAPQ = 10
_ALIGNMENT_MIN_BASEQ = 13
_REFERENCE_ALTS = {".", *SYMBOLIC_REFERENCE_ALTS}
_CIGAR = re.compile(r"(\d+)([MIDNSHP=X])")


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
    if confident and detected not in {"hg19", "hg38", "t2t"}:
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
    forward_strand = is_forward_strand_raw(parsed)
    unknown_strand: set[str] = set()
    for rsid, _, chrom, pos, genotype in parsed.rows:
        marker = by_id.get(rsid)
        if marker is not None and (chrom, pos) == (
            marker.chrom,
            marker.position(build),
        ):
            allele, _ = normalize_genotype(genotype)
            forward = normalize_strand_for_ref(
                allele, parsed.strand_quirks.get((rsid, chrom, pos))
            )
            call = _dosage(marker, tuple(forward))
            if (
                not forward_strand
                and {marker.counted, marker.other} in ({"A", "T"}, {"C", "G"})
                and call.dosage is not None
            ):
                unknown_strand.add(rsid)
                call = _MISSING
            calls.setdefault(rsid, []).append(call)
    if unknown_strand:
        message = f"Microarray strand unknown for: {', '.join(sorted(unknown_strand))}."
        current_result().warn("hirisplex_unknown_strand", message)
        human_output(message)
    return build, {rsid: _consensus(values) for rsid, values in calls.items()}


def _cfasta_calls(params: HirisPlexParams, path: Path) -> tuple[str, dict[str, Call]]:
    with ConsensusFastaReader(path) as reader:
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
                elif inserted.alleles is None and inserted.seq in {"A", "B"}:
                    # Only A/A and A/gap can establish this single-A insertion.
                    alleles = decode_insertion_seq(inserted.seq)
                insertion = _dosage(marker, alleles)
                if not insertion.dosage:
                    insertion = _MISSING
                    break
        calls[marker.rsid] = insertion
    return build, calls


def _write_targets(
    path: Path, build: str, contigs: Iterable[str], *, all_aliases: bool = False
) -> bool:
    order = {chrom: i for i, chrom in enumerate(contigs)}
    intervals: list[tuple[str, int, int]] = []
    for marker in PANEL:
        pos = marker.position(build)
        names = (
            *chromosome_aliases(marker.chrom),
            *chromosome_accessions(marker.chrom),
        )
        # Another build's accession is another sequence: these positions don't
        # apply to it.
        candidates = [
            name
            for name in names
            if name in order and accession_builds([name]) <= {build}
        ]
        if not all_aliases:
            candidates = candidates[:1]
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
    info: dict[str, str]

    @property
    def end(self) -> int:
        ref_end = self.pos + len(self.ref) - 1
        end = self.info.get("END", "")
        if end.isdecimal() and set(self.alts) <= _REFERENCE_ALTS:
            return max(ref_end, int(end))
        return ref_end

    def genotype(self) -> tuple[str, ...]:
        alleles = (self.ref, *self.alts)
        gt = self.sample.get("GT", "").replace("|", "/").split("/")
        if len(gt) != 2 or any(
            not index.isdecimal() or int(index) >= len(alleles) for index in gt
        ):
            return ()
        return tuple(alleles[int(index)] for index in gt)

    def rejection(self, min_dp: int, *, alignment: bool) -> Call | None:
        if self.sample.get("FT", "PASS") != "PASS":
            return _MISSING
        depth = self.sample.get("DP", ".")
        if self.end > self.pos and set(self.alts) <= _REFERENCE_ALTS:
            # An END-tagged reference block needs a block-wide floor; its
            # point DP doesn't show depth across the whole span.
            block = "END" in self.info
            measured = reference_depth(self.info, self.sample, block=block)
            if block and measured is None and min_dp > 0:
                return _MISSING
            if measured is not None:
                depth = str(measured)
        threshold = min_dp if alignment or depth != "." else 0
        policy = MicroarrayQuality(
            min_dp=threshold, min_gq=_ALIGNMENT_MIN_GQ if alignment else 0
        )
        gq = self.sample.get("GQ", ".")
        if alignment and gq == "." and len(self.alts) == 1:
            # bcftools can omit GQ for reference calls. Keep the observed
            # alternate (or unseen allele) so that PL still tests it.
            gq = likelihood_gq(self.sample.get("GT", "."), self.sample.get("PL", "."))
        reason = policy.rejection(depth, gq, self.record_filter)
        if reason == "low_dp":
            return _LOW_COVERAGE
        return _MISSING if reason else None


def _insertion_dosage(
    marker: Marker,
    pos: int,
    context: str,
    records: list[Record],
    min_dp: int,
    alignment: bool,
) -> Call:
    # Compare local haplotypes, so C>CA and either A>AA in the run match.
    inserted = context[0] + marker.counted + context[1:]
    direct = []
    points: dict[int, list[Call]] = {}
    for record in records:
        offset = record.pos - pos
        suffix = offset + len(record.ref)
        start, stop = max(0, offset), min(len(context), suffix)
        if (
            start < stop
            and context[start:stop] != record.ref[start - offset : stop - offset]
        ):
            return _MISSING
        called = record.genotype()
        hom_ref = called == (record.ref, record.ref)
        rejection = record.rejection(min_dp, alignment=alignment)
        if (
            offset <= 0
            and record.end >= pos + len(context) - 1
            and set(record.alts) <= _REFERENCE_ALTS
        ):
            direct.append(rejection or (Call(0) if hom_ref else _MISSING))
        elif 0 <= offset and suffix <= len(context):
            states = {
                allele: context[:offset] + allele + context[suffix:]
                for allele in (record.ref, *record.alts)
            }
            if inserted in states.values():
                haplotypes = tuple(states[allele] for allele in called)
                direct.append(
                    rejection
                    or (
                        Call(haplotypes.count(inserted))
                        if len(haplotypes) == 2
                        and set(haplotypes) <= {context, inserted}
                        else _MISSING
                    )
                )
            elif len(record.ref) == 1 and all(
                alt in _REFERENCE_ALTS or alt in {"A", "C", "G", "T"}
                for alt in record.alts
            ):
                if not hom_ref:
                    return _MISSING
                points.setdefault(offset, []).append(rejection or Call(0))
            else:
                return _MISSING
        else:
            return _MISSING
    if direct:
        return _consensus(direct)
    if not alignment:
        return _MISSING
    # The alignment caller can emit only point records for a reference
    # genotype. A zero here is provisional until checked against spanning reads.
    point_calls = [_consensus(points.get(offset, ())) for offset in range(len(context))]
    if all(call == Call(0) for call in point_calls):
        return Call(0)
    return _LOW_COVERAGE if _LOW_COVERAGE in point_calls else _MISSING


def _read_calls(
    path: Path, build: str, min_dp: int, *, alignment: bool = False
) -> dict[str, Call]:
    records: dict[str, list[Record]] = {}
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            if line.startswith("#CHROM") and len(line.rstrip().split("\t")) != 10:
                raise UsageError("HIrisPlex-S requires exactly one sample.")
            if line.startswith("#"):
                continue
            chrom, start, _, ref, alt, _, record_filter, info, fmt, value = (
                line.rstrip().split("\t")
            )
            records.setdefault(strip_chr_prefix(chrom), []).append(
                Record(
                    int(start),
                    ref.upper(),
                    tuple(alt.upper().split(",")),
                    dict(zip(fmt.split(":"), value.split(":"), strict=False)),
                    record_filter,
                    dict(
                        field.partition("=")[::2]
                        for field in info.split(";")
                        if "=" in field
                    ),
                )
            )
    calls = {}
    for marker in PANEL:
        pos, ref = marker.position(build), marker.reference(build)
        overlapping = [
            r
            for r in records.get(marker.chrom, ())
            if r.pos < pos + len(ref)
            and (r.end if marker.is_insertion else r.pos + len(r.ref) - 1) >= pos
        ]
        if marker.is_insertion:
            call = _insertion_dosage(marker, pos, ref, overlapping, min_dp, alignment)
        else:
            call = _consensus(
                (
                    record.rejection(min_dp, alignment=alignment)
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
    indexed_contigs = _indexed_contigs(path)
    # The header need not declare the contigs its records use.
    named = accession_builds(indexed_contigs)
    build = _choose_build(
        params, evidence.build or (named.pop() if len(named) == 1 else None)
    )
    names = header_samples(header)
    sample = names[vcf_sample_index(names, params.sample, path=path)]
    current_result().add_metrics(vcf_multisample=len(names) > 1)
    targets = work / "targets.tsv"
    # An unindexed header can be partial. Probe both spellings rather than
    # returning early, so the shared subsetter can detect and repair it.
    panel_contigs = sorted(
        {
            name
            for m in PANEL
            for name in (
                *chromosome_aliases(m.chrom),
                *chromosome_accessions(m.chrom),
            )
        }
    )
    if indexed_contigs and not _write_targets(targets, build, indexed_contigs):
        return build, {}

    def selection(repaired_contigs: list[str] | None) -> list[str]:
        if indexed_contigs and repaired_contigs is None:
            return ["--regions-file", str(targets), "--regions-overlap", "1"]
        if not _write_targets(
            targets, build, repaired_contigs or panel_contigs, all_aliases=True
        ):
            _write_targets(targets, build, panel_contigs, all_aliases=True)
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


def _read_spans_reference(fields: list[str], start: int, context: str) -> bool:
    pos, query = int(fields[3]), 0
    run_start = pos
    sequence, qualities = fields[9:11]
    for length, op in _CIGAR.findall(fields[5]):
        size = int(length)
        if op in "M=X":
            if run_start <= start and pos + size >= start + len(context):
                left = query + start - pos
                right = left + len(context)
                bases = qualities[left:right]
                return (
                    sequence[left:right].upper() == context
                    and len(bases) == len(context)
                    and all(ord(base) - 33 >= _ALIGNMENT_MIN_BASEQ for base in bases)
                )
            pos += size
            query += size
        else:
            if op in "DN":
                pos += size
            if op in "IS":
                query += size
            run_start = pos
    return False


def _has_spanning_reference_reads(
    path: Path, fasta: str, chrom: str, start: int, context: str, min_dp: int
) -> bool:
    region = f"{chrom}:{start}-{start + len(context) - 1}"
    # Ignore unmapped, secondary, QC-fail, duplicate and supplementary reads.
    result = run_command(
        [
            "samtools",
            "view",
            "-T",
            fasta,
            "-q",
            str(_ALIGNMENT_MIN_MAPQ),
            "-F",
            "0xF04",
            path,
            region,
        ],
        capture_output=True,
    )
    fragments: set[str] = set()
    for line in result.stdout.splitlines():
        fields = line.split("\t")
        flag = int(fields[1])
        if flag & 1 and not flag & 2:  # Match mpileup's exclusion of orphaned pairs.
            continue
        if _read_spans_reference(fields, start, context):
            fragments.add(fields[0])
            if len(fragments) >= max(1, min_dp):
                return True
    return False


def _alignment_calls(
    params: HirisPlexParams, path: Path, work: Path
) -> tuple[str, dict[str, Call]]:
    if params.min_dp > _ALIGNMENT_DEPTH_CAP:
        raise UsageError(f"--min-dp cannot exceed {_ALIGNMENT_DEPTH_CAP} for BAM/CRAM.")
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
    slice_regions: list[str] = []
    for marker in PANEL:
        chrom = match_chromosome_name(marker.chrom, lengths)
        if not chrom:
            continue
        pos = marker.position(build)
        ref_seq = marker.reference(build)
        start = max(1, pos - 500)
        end = min(lengths[chrom], pos + len(ref_seq) + 500)
        slice_regions.append(f"{chrom}:{start}-{end}")
    vcf = work / "calls.vcf"
    mpileup_args = [
        *ultima.bcftools_options(str(path))[0],
        "-B",
        "-C",
        "50",
        "-q",
        str(_ALIGNMENT_MIN_MAPQ),
        "-Q",
        str(_ALIGNMENT_MIN_BASEQ),
        "-d",
        str(_ALIGNMENT_DEPTH_CAP),
        "-L",
        str(_ALIGNMENT_DEPTH_CAP),
        "-a",
        "FORMAT/DP",
    ]
    with ExitStack() as copies:
        reads = Path(
            working_alignment_slice(
                copies,
                str(path),
                slice_regions,
                reference=fasta,
                access="sampled",
                lengths=lengths,
                disk=[(str(work), 16 * 1024 * 1024)],
                indexed=True,
            )
        )
        run_pipeline(
            targeted_genotype_pipeline(
                str(reads),
                fasta,
                ["-R", str(targets)],
                mpileup_args,
                ["--ploidy", "2"],
                [
                    "--keep-alts",
                    "--keep-unseen-allele",
                    "-a",
                    "GQ",
                    "-Ov",
                    "-o",
                    str(vcf),
                ],
                include_indels=True,
            ),
            description="Call HIrisPlex-S genotypes at target sites",
            stderr_dir=work,
            fail_fast=True,
        )
        calls = _read_calls(vcf, build, params.min_dp, alignment=True)
        for marker in PANEL:
            if marker.is_insertion and calls[marker.rsid] == Call(0):
                chrom = match_chromosome_name(marker.chrom, lengths)
                if not chrom or not _has_spanning_reference_reads(
                    reads,
                    fasta,
                    chrom,
                    marker.position(build),
                    marker.reference(build),
                    params.min_dp,
                ):
                    calls[marker.rsid] = _MISSING
    return build, calls


def run_hirisplex(params: HirisPlexParams) -> None:
    path = params.input.expanduser().absolute()
    verify_paths_exist({"--input": path})
    is_variant = is_vcf_path(path)
    is_alignment = path.suffix.lower() in {".bam", ".cram"}
    is_cfasta = is_cfasta_path(path)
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
        elif is_cfasta:
            build, calls = _cfasta_calls(params, path)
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
        input_stem(path) if is_variant or is_alignment or is_cfasta else raw_stem(path)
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

"""Independent implementation of the documented Chromato comparison method.

No Chromato source or data is used. See docs/qc-segments.md for the length
model and the differences from Chromato.
"""

from __future__ import annotations

import csv
import gzip
import json
import math
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._runtime import checkpoint
from wgsextract_cli.api._specs.qc import QcSegmentsParams
from wgsextract_cli.commands.ancestry import _relate_vcf
from wgsextract_cli.commands.qc._segment_raw import (
    BLOCK_STEP,
    MAX_AUTO_BLOCK,
    Calls,
    RawCalls,
    block_size_for,
    is_microarray,
    raw_pair_sites,
    raw_panel_calls,
    read_raw_calls,
    varies,
)
from wgsextract_cli.core.alignment.metadata import get_bam_header
from wgsextract_cli.core.builds import build_from_chr1_length, canonical_build
from wgsextract_cli.core.chromosomes import autosome_lengths, chromosome_name
from wgsextract_cli.core.dependency_checks import verify_dependencies
from wgsextract_cli.core.genetic_map import SOURCE as GENETIC_MAP_SOURCE
from wgsextract_cli.core.genetic_map import bundled_genetic_map
from wgsextract_cli.core.output_location import default_output_directory
from wgsextract_cli.core.paths import expand_path
from wgsextract_cli.core.raw.segment_match import GeneticMapConverter
from wgsextract_cli.core.ref_library.resolver import header_contig_lengths
from wgsextract_cli.core.results import current_result, human_output
from wgsextract_cli.core.temp_directory import scratch_parent
from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.core.variant_files import verify_paths_exist

DEFAULT_MIN_MB = 6.0
DEFAULT_MAX_GAP = 500_000
DEFAULT_HARD_MATCH_SNPS = 100
# Of SNPs that vary within the pair. Tuned on GIAB pairs at the markers of four
# microarray combinations (docs/qc-segments.md).
RAW_HARD_MATCH_SNPS = 30

# The cM length of a chromosome's 1-based inclusive interval.
LengthCm = Callable[[str, int, int], float]


@dataclass
class Block:
    chromosome: str
    start: int
    end: int
    full: int = 0
    half: int = 0
    mismatch: int = 0
    unknown: int = 0
    first_called: int = 0
    last_called: int = 0
    state: str = "unknown"
    # Full matches that are not evidence of sharing (see _segment_raw.varies).
    uninformative: int = 0

    @property
    def called(self) -> int:
        return self.full + self.half + self.mismatch

    @property
    def evidence(self) -> int:
        return self.called - self.uninformative


@dataclass(frozen=True)
class Segment:
    chromosome: str
    start: int
    end: int
    length_mb: float
    full: int
    half: int
    mismatch: int
    length_cm: float


def effective_thresholds(
    params: QcSegmentsParams, *, microarray: bool = False
) -> QcSegmentsParams:
    """The thresholds with their defaults filled in; safe to apply twice."""
    block_size = params.block_size or BLOCK_STEP
    return replace(
        params,
        block_size=block_size,
        max_gap=params.max_gap or max(DEFAULT_MAX_GAP, block_size),
        hard_match_snps=params.hard_match_snps
        or (RAW_HARD_MATCH_SNPS if microarray else DEFAULT_HARD_MATCH_SNPS),
        min_mb=DEFAULT_MIN_MB
        if params.min_mb is None and params.min_cm is None
        else params.min_mb,
    )


def linear_length_cm(lengths: dict[str, int]) -> LengthCm:
    """Each chromosome's genetic length spread evenly over its bases."""
    converter = GeneticMapConverter()

    def length_cm(chromosome: str, start: int, end: int) -> float:
        length = lengths[chromosome]
        return converter.bp_to_cm(chromosome, end, length) - converter.bp_to_cm(
            chromosome, start - 1, length
        )

    return length_cm


def choose_cm_model(
    requested: str | None, sites: list[_relate_vcf.Site], lengths: dict[str, int]
) -> tuple[str, LengthCm]:
    """The requested model, or the genetic map where one covers the build."""
    if requested != "linear":
        build = canonical_build(build_from_chr1_length(lengths))
        genetic_map = bundled_genetic_map(build)
        compared = {chromosome_name(s.contig, prefixed=False) for s in sites}
        if genetic_map and compared <= genetic_map.chromosomes.keys():
            return "map", genetic_map.length_cm
        if requested == "map":
            raise UsageError(
                f"No genetic map is bundled for build {build}. "
                "Use --cm-model linear for an even-rate estimate."
            )
    return "linear", linear_length_cm(lengths)


def _log_likelihood(block: Block, rate: float) -> float:
    # The binomial coefficient cancels when comparing the two models.
    return block.mismatch * math.log(rate) + (
        block.evidence - block.mismatch
    ) * math.log1p(-rate)


def assign_blocks(blocks: list[Block], params: QcSegmentsParams) -> None:
    """Hard anchors constrain one transition per intervening run.

    Ties use the earliest split; unanchored runs stay unshared. Unknown
    blocks carry no likelihood and never become classified evidence.
    """
    hard_match_snps = params.hard_match_snps or DEFAULT_HARD_MATCH_SNPS
    anchors = []
    for i, block in enumerate(blocks):
        if not block.called:
            continue
        if (
            block.mismatch >= params.hard_mismatch_snps
            and block.mismatch / block.evidence >= params.hard_mismatch_rate
        ):
            block.state = "unshared"
        elif block.evidence - block.mismatch >= hard_match_snps:
            block.state = "shared"
        else:
            continue
        anchors.append(i)
    for left, right in zip([-1, *anchors], [*anchors, len(blocks)], strict=True):
        run = blocks[left + 1 : right]
        before = blocks[left].state if left >= 0 else "unshared"
        after = blocks[right].state if right < len(blocks) else "unshared"
        rates = {
            "shared": params.shared_mismatch_rate,
            "unshared": params.unshared_mismatch_rate,
        }
        scores_before = [_log_likelihood(b, rates[before]) for b in run]
        scores_after = [_log_likelihood(b, rates[after]) for b in run]
        score = sum(scores_after)
        best_score, split = score, 0
        for i, (a, b) in enumerate(zip(scores_before, scores_after, strict=True), 1):
            score += a - b
            if score > best_score:
                best_score, split = score, i
        for i, block in enumerate(run):
            if block.called:
                block.state = before if i < split else after


def _finish_segment(
    run: list[Block],
    segments: list[Segment],
    length_cm_of: LengthCm,
    params: QcSegmentsParams,
) -> None:
    if not run:
        return
    full = sum(b.full for b in run)
    half = sum(b.half for b in run)
    mismatch = sum(b.mismatch for b in run)
    length = (run[-1].end - run[0].start + 1) / 1e6
    length_cm = length_cm_of(run[0].chromosome, run[0].start, run[-1].end)
    if (
        full + half + mismatch >= params.min_snps
        and length >= (params.min_mb or 0)
        and length_cm >= (params.min_cm or 0)
    ):
        segments.append(
            Segment(
                run[0].chromosome,
                run[0].start,
                run[-1].end,
                length,
                full,
                half,
                mismatch,
                length_cm,
            )
        )
    run.clear()


def compare_sites(
    sites: list[_relate_vcf.Site],
    calls_a: Calls,
    calls_b: Calls,
    lengths: dict[str, int],
    params: QcSegmentsParams,
    *,
    varying_only: bool = False,
    length_cm_of: LengthCm | None = None,
) -> tuple[list[Block], list[Segment]]:
    """Blocks and segments; with ``varying_only``, only SNPs that show both
    alleles within the pair are evidence, though all are counted. cM are
    linear without ``length_cm_of``."""
    params = effective_thresholds(params)
    length_cm_of = length_cm_of or linear_length_cm(lengths)
    assert params.block_size is not None and params.max_gap is not None
    blocks: list[Block] = []
    segments: list[Segment] = []
    for chromosome in dict.fromkeys(s.contig for s in sites):
        groups: list[list[Block]] = [[]]
        previous_called = 0
        for site in (s for s in sites if s.contig == chromosome):
            key = (site.contig, site.pos)
            a, b = calls_a.get(key), calls_b.get(key)
            called = a is not None and b is not None
            start = (site.pos - 1) // params.block_size * params.block_size + 1
            if (
                called
                and previous_called
                and site.pos - previous_called > params.max_gap
            ):
                # Unknown sites in this bin belong with the new called site;
                # emitting it in both groups would duplicate its coordinates.
                trailing = groups[-1]
                moved = (
                    [trailing.pop()] if trailing and trailing[-1].start == start else []
                )
                groups.append(moved)
            group = groups[-1]
            if not group or group[-1].start != start:
                group.append(
                    Block(
                        chromosome,
                        start,
                        min(start + params.block_size - 1, lengths[chromosome]),
                    )
                )
            block = group[-1]
            if a is None or b is None:
                block.unknown += 1
                continue
            previous_called = site.pos
            block.first_called = block.first_called or site.pos
            block.last_called = site.pos
            if sorted(a) == sorted(b):
                block.full += 1
                if varying_only and not varies(a, b):
                    block.uninformative += 1
            elif set(a) & set(b):
                block.half += 1
            else:
                block.mismatch += 1
        for group in groups:
            assign_blocks(group, params)
            blocks.extend(group)
            run: list[Block] = []

            for block in group:
                if block.state == "unshared":
                    _finish_segment(run, segments, length_cm_of, params)
                elif block.state == "shared":
                    if (
                        run
                        and block.first_called - run[-1].last_called > params.max_gap
                    ):
                        _finish_segment(run, segments, length_cm_of, params)
                    run.append(block)
            _finish_segment(run, segments, length_cm_of, params)
        checkpoint()
    return blocks, segments


def read_calls(path: Path) -> Calls:
    calls: Calls = {}
    with gzip.open(path, "rt", encoding="utf-8") as source:
        for line in source:
            if line.startswith("#"):
                continue
            cells = line.rstrip().split("\t")
            gt = cells[9].split(":")[0].replace("|", "/").split("/")
            if len(gt) != 2 or any(g not in ("0", "1") for g in gt):
                continue
            alleles = (cells[3], cells[4])
            calls[cells[0], int(cells[1])] = (alleles[int(gt[0])], alleles[int(gt[1])])
    return calls


def _validate_inputs(paths: list[Path]) -> tuple[list[str], dict[str, int]]:
    headers = [get_bam_header(str(p)) for p in paths]
    lengths = [header_contig_lengths(h) for h in headers]
    builds = [canonical_build(build_from_chr1_length(n)) for n in lengths]
    if None in builds or len(set(builds)) != 1:
        raise UsageError(
            "Every VCF input and --sites need the same confirmed reference build (chr1 length); no build conversion is performed."
        )
    panel_lengths = lengths[-1]
    for p, h in zip(paths[:-1], headers[:-1], strict=True):
        row = next((line for line in h.splitlines() if line.startswith("#CHROM")), "")
        if len(row.split("\t")) != 10:
            raise UsageError(f"{p}: qc segments requires one sample per VCF.")
    return headers, panel_lengths


@dataclass
class Comparison:
    """Both people's calls at the compared sites."""

    sites: list[_relate_vcf.Site]
    calls_a: Calls
    calls_b: Calls
    lengths: dict[str, int]
    inputs: list[dict[str, object]]
    ref_disagreements: int = 0
    unresolved_alleles: int = 0


def _panel_sites(path: Path, lengths: dict[str, int]) -> list[_relate_vcf.Site]:
    sites = _relate_vcf.read_sites(str(path))
    seen = set()
    for s in sites:
        key = (s.contig, s.pos)
        if (
            not _relate_vcf._autosome(s.contig)
            or s.contig not in lengths
            or not 1 <= s.pos <= lengths[s.contig]
            or len(s.ref) != 1
            or len(s.alt) != 1
            or s.ref not in "ACGT"
            or s.alt not in "ACGT"
            or s.ref == s.alt
            or key in seen
        ):
            raise UsageError(
                "--sites must contain unique biallelic autosomal SNPs within its declared contig lengths."
            )
        seen.add(key)
    if not sites:
        raise UsageError("--sites contains no SNPs.")
    sites.sort(key=lambda s: (int(chromosome_name(s.contig, prefixed=False)), s.pos))
    return sites


def _vcf_calls(
    path: Path,
    header: str,
    sites: list[_relate_vcf.Site],
    canonical: str,
    folder: Path,
) -> tuple[Calls, set[tuple[str, int]], dict[str, object]]:
    """The VCF's calls at the panel, the sites whose REF disagrees with it, and
    how the VCF covers the panel."""
    folder.mkdir()
    name = next(line for line in header.splitlines() if line.startswith("#CHROM"))
    vcf, (coverage,) = _relate_vcf.prepare(
        str(path),
        header,
        canonical,
        folder,
        [name.split("\t")[9]],
        command="qc segments",
    )
    if coverage.variants_only and not coverage.filled:
        raise UsageError(
            f"{path}: variants-only input did not pass the whole-genome checks. "
            "Absent sites cannot be treated as reference. Use an all-sites VCF "
            "or a variants-only VCF with an AF panel."
        )
    calls = read_calls(Path(vcf))
    # Preparation may infer reference only at absent records. Present
    # but unresolved/non-diploid records must never inherit that call.
    ref_disagreements: set[tuple[str, int]] = set()
    panel = {(s.contig, s.pos): s for s in sites}
    for line in _relate_vcf._query(str(path), header, canonical).splitlines():
        fields = line.split("\t")
        key = (fields[0], int(fields[1]))
        site = panel.get(key)
        if site is None:
            continue
        if fields[2].upper() != site.ref:
            ref_disagreements.add(key)
        gt = fields[5].replace("|", "/").split("/")
        alleles = [fields[2].upper(), *fields[3].upper().split(",")]
        if (
            fields[4] not in (".", "PASS", "RefCall")
            or len(gt) != 2
            or any(
                not g.isdigit()
                or int(g) >= len(alleles)
                or alleles[int(g)] not in (site.ref, site.alt)
                for g in gt
            )
            or fields[2].upper() != site.ref
        ):
            calls.pop(key, None)
    return (
        calls,
        ref_disagreements,
        {
            "input": str(path),
            "type": "vcf",
            "filled": coverage.filled,
            "variants_only": coverage.variants_only,
            "ratio": coverage.ratio,
        },
    )


def _raw_facts(raw: RawCalls) -> dict[str, object]:
    return {
        "input": str(raw.path),
        "type": "microarray",
        "build": raw.build,
        "build_evidence": raw.evidence,
        "called_autosomal_snps": len(raw.calls),
    }


def _compare_raw_pair(a: RawCalls, b: RawCalls) -> Comparison:
    if a.build != b.build:
        raise UsageError(
            f"The microarray files use different builds ({a.build} and {b.build}). "
            "Convert one first with microarray liftover."
        )
    lengths = autosome_lengths(a.build)
    assert lengths is not None
    sites, calls_a, calls_b, unresolved = raw_pair_sites(a, b)
    return Comparison(
        sites,
        calls_a,
        calls_b,
        lengths,
        [_raw_facts(a), _raw_facts(b)],
        unresolved_alleles=unresolved,
    )


def _compare_on_panel(
    inputs: list[Path], raws: list[RawCalls | None], panel: Path, base: Path
) -> Comparison:
    """Calls at a named panel; a microarray file narrows it to its markers."""
    vcfs = [p for p, raw in zip(inputs, raws, strict=True) if raw is None]
    headers, lengths = _validate_inputs([*vcfs, panel])
    build = canonical_build(build_from_chr1_length(lengths))
    for raw in raws:
        if raw is not None and raw.build != build:
            raise UsageError(
                f"{raw.path} uses {raw.build}, but --sites uses {build}. "
                "Convert the microarray file first with microarray liftover."
            )
    sites = _panel_sites(panel, lengths)
    for header in headers[:-1]:
        input_lengths = header_contig_lengths(header)
        if any(input_lengths.get(s.contig) != lengths[s.contig] for s in sites):
            raise UsageError(
                "VCF and --sites contig names and lengths must agree at panel sites; use a matching local SNP panel."
            )
    prepared: list[Calls] = []
    facts: list[dict[str, object]] = []
    ref_disagreements: set[tuple[str, int]] = set()
    unresolved = 0
    vcf_headers = iter(headers)
    with tempfile.TemporaryDirectory(
        dir=scratch_parent(base), prefix=".segments_"
    ) as temp:
        work = Path(temp)
        canonical = _relate_vcf.canonical_sites(str(panel), work) if vcfs else ""
        for i, (path, raw) in enumerate(zip(inputs, raws, strict=True)):
            if raw is None:
                calls, disagreements, fact = _vcf_calls(
                    path, next(vcf_headers), sites, canonical, work / str(i)
                )
                ref_disagreements |= disagreements
            else:
                calls, count = raw_panel_calls(raw, sites)
                unresolved += count
                fact = _raw_facts(raw)
            prepared.append(calls)
            facts.append(fact)
    # A REF disagreement makes the panel orientation uncertain for both
    # people, including reference calls inferred at absent records.
    for calls in prepared:
        for key in ref_disagreements:
            calls.pop(key, None)
    for raw in raws:
        if raw is not None:
            sites = [
                s
                for s in sites
                if (chromosome_name(s.contig, prefixed=False), s.pos) in raw.markers
            ]
    if not sites:
        raise UsageError("--sites and the microarray file share no markers.")
    return Comparison(
        sites,
        prepared[0],
        prepared[1],
        lengths,
        facts,
        len(ref_disagreements),
        unresolved,
    )


def run_segments(params: QcSegmentsParams) -> None:
    inputs = [Path(expand_path(p)) for p in (params.input, params.input2)]
    panel = Path(expand_path(params.sites)) if params.sites else None
    paths = [*inputs, *([panel] if panel else [])]
    verify_paths_exist({str(i): str(p) for i, p in enumerate(paths)})
    microarray = [is_microarray(p) for p in inputs]
    if panel is None and not all(microarray):
        raise UsageError(
            "--sites is required when an input is a VCF: name a local SNP panel "
            "to compare at. Two microarray files need no panel."
        )
    if panel is not None:
        verify_dependencies(["bcftools", "bgzip", "tabix", "samtools"])
    raws = [
        read_raw_calls(p) if m else None
        for p, m in zip(inputs, microarray, strict=True)
    ]
    result = current_result()
    for p in paths:
        result.add_input(p)
    base = (
        Path(expand_path(params.outdir))
        if params.outdir
        else default_output_directory([params.input])
    )
    assert base is not None
    if panel is not None:
        base.mkdir(parents=True, exist_ok=True)
        compared = _compare_on_panel(inputs, raws, panel, base)
    else:
        first, second = raws
        assert first is not None and second is not None
        compared = _compare_raw_pair(first, second)
        base.mkdir(parents=True, exist_ok=True)
    chosen_from_markers = params.block_size is None and any(microarray)
    if chosen_from_markers:
        matches = effective_thresholds(params, microarray=True).hard_match_snps
        assert matches is not None
        params = replace(
            params,
            block_size=block_size_for(
                compared.calls_a,
                compared.calls_b,
                matches,
                params.max_gap or MAX_AUTO_BLOCK,
            ),
        )
    params = effective_thresholds(params, microarray=any(microarray))
    sites, lengths = compared.sites, compared.lengths
    cm_model, length_cm_of = choose_cm_model(params.cm_model, sites, lengths)
    blocks, segments = compare_sites(
        sites,
        compared.calls_a,
        compared.calls_b,
        lengths,
        params,
        varying_only=any(microarray),
        length_cm_of=length_cm_of,
    )
    outdir = Path(tempfile.mkdtemp(prefix="segments_", dir=base))
    result.set_manifest_stem(outdir / "segments")
    table = outdir / "segments.tsv"
    with table.open("w", encoding="utf-8", newline="") as dest:
        writer = csv.writer(dest, delimiter="\t")
        writer.writerow(Segment.__dataclass_fields__)
        writer.writerows(asdict(s).values() for s in segments)
    block_table = outdir / "blocks.tsv.gz"
    with gzip.open(block_table, "wt", encoding="utf-8", newline="") as dest:
        writer = csv.writer(dest, delimiter="\t")
        writer.writerow(Block.__dataclass_fields__)
        writer.writerows(asdict(b).values() for b in blocks)
    analogues = {}
    for c in dict.fromkeys(s.contig for s in sites):
        classified = sum(
            b.end - b.start + 1 for b in blocks if b.chromosome == c and b.called
        )
        matching = sum(
            b.end - b.start + 1
            for b in blocks
            if b.chromosome == c
            and b.called
            and any(
                s.chromosome == c and s.start <= b.start and b.end <= s.end
                for s in segments
            )
        )
        analogues[c] = lengths[c] / 1e6 * matching / classified if classified else None
    segment_total_mb = sum(s.length_mb for s in segments)
    segment_total_cm = sum(s.length_cm for s in segments)
    summary = {
        "segment_total_mb": segment_total_mb,
        "segment_total_cm": segment_total_cm,
        "cm_model": cm_model,
        "genetic_map": GENETIC_MAP_SOURCE if cm_model == "map" else None,
        "segments": len(segments),
        "compared_sites": len(sites),
        "full_matches": sum(b.full for b in blocks),
        "half_matches": sum(b.half for b in blocks),
        "mismatches": sum(b.mismatch for b in blocks),
        "uninformative_matches": sum(b.uninformative for b in blocks),
        "unknown_sites": sum(b.unknown for b in blocks),
        "chromato_style": {
            "label": "physical-length analogue (not cM; not Chromato output)",
            "per_chromosome_mb": analogues,
            "total_mb": sum(v for v in analogues.values() if v is not None)
            if any(v is not None for v in analogues.values())
            else None,
        },
        "thresholds": {
            k: v
            for k, v in asdict(params).items()
            if k.endswith(("snps", "rate"))
            or k in ("min_mb", "min_cm", "block_size", "max_gap")
        },
        "block_size_source": "shared marker density"
        if chosen_from_markers
        else "setting",
        "sites": str(params.sites) if params.sites else None,
        "inputs": compared.inputs,
        "panel_ref_disagreement_sites": compared.ref_disagreements,
        "unresolved_allele_sites": compared.unresolved_alleles,
    }
    summary_path = outdir / "summary.json"
    summary_path.write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    result.add_output(table, "segments", metrics={"rows": len(segments)})
    result.add_output(block_table, "segment_blocks", metrics={"rows": len(blocks)})
    result.add_output(summary_path, "segments_summary")
    result.add_metrics(
        segment_total_mb=segment_total_mb,
        segment_total_cm=segment_total_cm,
        segments=len(segments),
    )
    human_output(
        f"{len(segments)} shared segments; segment total {segment_total_mb:.3f} Mb "
        f"(about {segment_total_cm:.1f} cM, "
        f"{'genetic map' if cm_model == 'map' else 'linear estimate'})."
    )
    if cm_model == "linear" and params.cm_model is None:
        human_output(
            "No genetic map is bundled for this build, so cM are spread evenly "
            "along each chromosome."
        )
    if chosen_from_markers:
        human_output(
            f"Compared {len(sites)} sites in {params.block_size} base blocks, "
            "sized to the markers the inputs share."
        )
    human_output(f"Saved in {outdir}")


cmd_segments = cli_handler(QcSegmentsParams, run_segments)

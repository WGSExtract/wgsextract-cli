"""Independent implementation of the documented Chromato comparison method.

No Chromato source or data is used. See docs/qc-segments.md for the physical
length model and the differences from Chromato.
"""

from __future__ import annotations

import csv
import gzip
import json
import math
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._runtime import checkpoint
from wgsextract_cli.api._specs.qc import QcSegmentsParams
from wgsextract_cli.commands.ancestry import _relate_vcf
from wgsextract_cli.core.alignment.metadata import get_bam_header
from wgsextract_cli.core.builds import build_from_chr1_length, canonical_build
from wgsextract_cli.core.dependency_checks import verify_dependencies
from wgsextract_cli.core.output_location import default_output_directory
from wgsextract_cli.core.paths import expand_path
from wgsextract_cli.core.ref_library.resolver import header_contig_lengths
from wgsextract_cli.core.results import current_result, human_output
from wgsextract_cli.core.temp_directory import scratch_parent
from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.core.variant_files import verify_paths_exist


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

    @property
    def called(self) -> int:
        return self.full + self.half + self.mismatch


@dataclass(frozen=True)
class Segment:
    chromosome: str
    start: int
    end: int
    length_mb: float
    full: int
    half: int
    mismatch: int


def _log_likelihood(block: Block, rate: float) -> float:
    # The binomial coefficient cancels when comparing the two models.
    return block.mismatch * math.log(rate) + (
        block.called - block.mismatch
    ) * math.log1p(-rate)


def assign_blocks(blocks: list[Block], params: QcSegmentsParams) -> None:
    """Hard anchors constrain one transition per intervening run.

    Ties use the earliest split; unanchored runs stay unshared. Unknown
    blocks carry no likelihood and never become classified evidence.
    """
    anchors = []
    for i, block in enumerate(blocks):
        if not block.called:
            continue
        if (
            block.mismatch >= params.hard_mismatch_snps
            and block.mismatch / block.called >= params.hard_mismatch_rate
        ):
            block.state = "unshared"
        elif block.full + block.half >= params.hard_match_snps:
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
    run: list[Block], segments: list[Segment], params: QcSegmentsParams
) -> None:
    if not run:
        return
    full = sum(b.full for b in run)
    half = sum(b.half for b in run)
    mismatch = sum(b.mismatch for b in run)
    length = (run[-1].end - run[0].start + 1) / 1e6
    if full + half + mismatch >= params.min_snps and length >= params.min_mb:
        segments.append(
            Segment(
                run[0].chromosome,
                run[0].start,
                run[-1].end,
                length,
                full,
                half,
                mismatch,
            )
        )
    run.clear()


def compare_sites(
    sites: list[_relate_vcf.Site],
    calls_a: dict[tuple[str, int], tuple[str, str]],
    calls_b: dict[tuple[str, int], tuple[str, str]],
    lengths: dict[str, int],
    params: QcSegmentsParams,
) -> tuple[list[Block], list[Segment]]:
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
                    _finish_segment(run, segments, params)
                elif block.state == "shared":
                    if (
                        run
                        and block.first_called - run[-1].last_called > params.max_gap
                    ):
                        _finish_segment(run, segments, params)
                    run.append(block)
            _finish_segment(run, segments, params)
        checkpoint()
    return blocks, segments


def read_calls(path: Path) -> dict[tuple[str, int], tuple[str, str]]:
    calls = {}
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
            "Both VCFs and --sites need the same confirmed reference build (chr1 length); no build conversion is performed."
        )
    panel_lengths = lengths[-1]
    for p, h in zip(paths[:2], headers[:2], strict=True):
        row = next((line for line in h.splitlines() if line.startswith("#CHROM")), "")
        if len(row.split("\t")) != 10:
            raise UsageError(f"{p}: qc segments requires one sample per VCF.")
    return headers, panel_lengths


def run_segments(params: QcSegmentsParams) -> None:
    paths = [Path(expand_path(p)) for p in (params.input, params.input2, params.sites)]
    verify_paths_exist({str(i): str(p) for i, p in enumerate(paths)})
    verify_dependencies(["bcftools", "bgzip", "tabix", "samtools"])
    headers, lengths = _validate_inputs(paths)
    sites = _relate_vcf.read_sites(str(paths[-1]))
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
    for header in headers[:2]:
        input_lengths = header_contig_lengths(header)
        if any(input_lengths.get(s.contig) != lengths[s.contig] for s in sites):
            raise UsageError(
                "VCF and --sites contig names and lengths must agree at panel sites; use a matching local SNP panel."
            )
    sites.sort(key=lambda s: (int(s.contig.removeprefix("chr")), s.pos))
    result = current_result()
    for p in paths:
        result.add_input(p)
    base = (
        Path(expand_path(params.outdir))
        if params.outdir
        else default_output_directory([params.input])
    )
    assert base is not None
    base.mkdir(parents=True, exist_ok=True)
    coverage = []
    with tempfile.TemporaryDirectory(
        dir=scratch_parent(base), prefix=".segments_"
    ) as temp:
        work = Path(temp)
        canonical = _relate_vcf.canonical_sites(str(paths[-1]), work)
        prepared = []
        ref_disagreements: set[tuple[str, int]] = set()
        for i, (p, h) in enumerate(zip(paths[:2], headers[:2], strict=True)):
            folder = work / str(i)
            folder.mkdir()
            name = next(
                line for line in h.splitlines() if line.startswith("#CHROM")
            ).split("\t")[9]
            vcf, input_coverage = _relate_vcf.prepare(
                str(p), h, canonical, folder, [name], command="qc segments"
            )
            if any(c.variants_only and not c.filled for c in input_coverage):
                raise UsageError(
                    f"{p}: variants-only input did not pass the whole-genome checks. "
                    "Absent sites cannot be treated as reference. Use an all-sites VCF "
                    "or a variants-only VCF with an AF panel."
                )
            coverage.append(
                {
                    "input": str(p),
                    "filled": input_coverage[0].filled,
                    "variants_only": input_coverage[0].variants_only,
                    "ratio": input_coverage[0].ratio,
                }
            )
            calls = read_calls(Path(vcf))
            # Preparation may infer reference only at absent records. Present
            # but unresolved/non-diploid records must never inherit that call.
            original = _relate_vcf._query(str(p), h, canonical)
            panel = {(s.contig, s.pos): s for s in sites}
            for line in original.splitlines():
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
            prepared.append(calls)
        # A REF disagreement makes the panel orientation uncertain for both
        # people, including reference calls inferred at absent records.
        for calls in prepared:
            for key in ref_disagreements:
                calls.pop(key, None)
        blocks, segments = compare_sites(
            sites, prepared[0], prepared[1], lengths, params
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
    summary = {
        "segment_total_mb": segment_total_mb,
        "segments": len(segments),
        "full_matches": sum(b.full for b in blocks),
        "half_matches": sum(b.half for b in blocks),
        "mismatches": sum(b.mismatch for b in blocks),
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
            if k.endswith(("snps", "rate")) or k in ("min_mb", "block_size", "max_gap")
        },
        "sites": str(params.sites),
        "inputs": coverage,
        "panel_ref_disagreement_sites": len(ref_disagreements),
    }
    summary_path = outdir / "summary.json"
    summary_path.write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    result.add_output(table, "segments", metrics={"rows": len(segments)})
    result.add_output(block_table, "segment_blocks", metrics={"rows": len(blocks)})
    result.add_output(summary_path, "segments_summary")
    result.add_metrics(segment_total_mb=segment_total_mb, segments=len(segments))
    human_output(
        f"{len(segments)} shared segments; segment total {summary['segment_total_mb']:.3f} Mb."
    )
    human_output(f"Saved in {outdir}")


cmd_segments = cli_handler(QcSegmentsParams, run_segments)

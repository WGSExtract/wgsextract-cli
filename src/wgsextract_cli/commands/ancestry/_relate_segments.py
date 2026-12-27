"""``ancestry relate --segments``: ``qc segments`` for every pair of a run.

Each sample's calls at the panel are read once and kept as one byte per site,
so memory grows with the number of samples and time with the number of pairs.
One pair's blocks are held at a time.
"""

from __future__ import annotations

import re
import shutil
import tempfile
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from wgsextract_cli.api._specs.qc import QcSegmentsParams
from wgsextract_cli.commands.ancestry import _relate_vcf
from wgsextract_cli.commands.qc import segments as engine
from wgsextract_cli.core.alignment.metadata import get_bam_header
from wgsextract_cli.core.results import human_output, warn
from wgsextract_cli.core.table_writer import Column, Value
from wgsextract_cli.core.utils import UsageError

if TYPE_CHECKING:
    import numpy as np

OPTION = "--segment-sites"
UNSUPPORTED = {
    "alignment": "BAM and CRAM files aren't compared by segments yet; give a VCF called from it",
    "cfasta": "consensus FASTA files aren't compared by segments yet; give a VCF",
    "sketch": "a .somalier sketch has too few sites for segments; give the VCF it came from",
}
SEGMENT_COLUMNS = (
    Column("segments", "INTEGER", "Shared segments kept; empty if skipped."),
    Column("segment_total_mb", "REAL", "Their total length in Mb.", ".3f"),
    Column("segment_total_cm", "REAL", "Their total linear cM estimate.", ".1f"),
    Column("largest_segment_cm", "REAL", "The longest one's linear cM.", ".1f"),
    Column("segments_file", "TEXT", "The pair's segments.tsv, relative to this table."),
    Column("segments_skipped", "TEXT", "Why the pair has no segment comparison."),
)
_FOLDER_NAME = 60


class SourceInput(Protocol):
    """What this module reads of ``relate.Input``."""

    path: str
    kind: str
    header: str
    names: list[str]
    prefix: str
    coverage: list[_relate_vcf.Coverage]
    prepared: str | None


@dataclass(frozen=True)
class Panel:
    path: Path
    sites: list[_relate_vcf.Site]
    layout: engine.SiteLayout
    lengths: dict[str, int]
    header: str


@dataclass(frozen=True)
class SampleCalls:
    """One sample's panel calls: 0 unknown, else 1 + its count of ALT alleles."""

    codes: np.ndarray | None = None
    # Panel indices whose REF disagrees with the input's.
    ref_disagreements: frozenset[int] = frozenset()
    facts: dict[str, object] | None = None
    skipped: str = ""


@dataclass(frozen=True)
class PairSegments:
    saved: engine.SavedSegments | None = None
    file: str = ""
    skipped: tuple[str, ...] = ()

    def row(self) -> list[Value]:
        if self.saved is None:
            return [None, None, None, None, None, "; ".join(self.skipped)]
        return [
            self.saved.segments,
            self.saved.total_mb,
            self.saved.total_cm,
            self.saved.largest_cm,
            self.file,
            None,
        ]


def load_panel(path: Path) -> Panel:
    header = get_bam_header(str(path))
    lengths = engine.confirmed_lengths([header], OPTION)
    sites = engine.panel_sites(path, lengths, OPTION)
    return Panel(path, sites, engine.SiteLayout(sites), lengths, header)


def _refusal(item: SourceInput, panel: Panel) -> str:
    """Why no sample of this input can be compared at the panel, if so."""
    if item.kind != "vcf":
        return UNSUPPORTED[item.kind]
    try:
        engine.confirmed_lengths([item.header, panel.header], OPTION)
        engine.check_contigs(
            item.header, set(panel.layout.chromosomes), panel.lengths, OPTION
        )
    except UsageError as error:
        return str(error)
    return ""


def read_samples(
    items: Iterable[SourceInput], panel: Panel, work: Path, *, reuse: bool
) -> dict[str, SampleCalls]:
    """Every sample's calls at the panel. ``reuse``: the panel is also --sites,
    where each VCF's calls were already prepared for its sketch."""
    import numpy as np

    index = {(s.contig, s.pos): i for i, s in enumerate(panel.sites)}
    canonical = ""
    samples: dict[str, SampleCalls] = {}
    for item in items:
        names = [item.prefix + name for name in item.names]
        if reason := _refusal(item, panel):
            samples.update(dict.fromkeys(names, SampleCalls(skipped=reason)))
            continue
        if not canonical:
            folder = work / "segments"
            folder.mkdir()
            canonical = _relate_vcf.canonical_sites(str(panel.path), folder)
        with tempfile.TemporaryDirectory(dir=work, prefix="segments_") as temp:
            if reuse and item.prepared:
                prepared, coverage = item.prepared, item.coverage
            else:
                prepared, coverage = _relate_vcf.prepare(
                    item.path, item.header, canonical, Path(temp), item.names
                )
            calls_of, disagreements = engine.vcf_calls(
                Path(item.path),
                item.header,
                panel.sites,
                canonical,
                Path(prepared),
                len(names),
            )
            rows = frozenset(index[key] for key in disagreements)
            for name, sample, calls in zip(names, coverage, calls_of, strict=True):
                if unusable := engine.unusable_reason(sample):
                    samples[name] = SampleCalls(skipped=unusable)
                    continue
                codes = np.zeros(len(panel.sites), dtype=np.uint8)
                for key, call in calls.items():
                    row = index[key]
                    codes[row] = 1 + call.count(panel.sites[row].alt)
                facts = {
                    **engine.vcf_facts(Path(item.path), sample),
                    "sample": name,
                }
                samples[name] = SampleCalls(codes, rows, facts)
    return samples


def _match_table() -> np.ndarray:
    """``match_code`` for each pair of ``SampleCalls`` codes."""
    import numpy as np

    genotypes = (None, ("R", "R"), ("R", "A"), ("A", "A"))
    return np.array(
        [[engine.match_code(a, b) for b in genotypes] for a in genotypes],
        dtype=np.uint8,
    )


def _too_sparse(blocks: list[engine.Block], params: QcSegmentsParams) -> str:
    """Why a report of no segments would mean nothing for this pair, if so."""
    called = sum(b.called for b in blocks)
    if called < params.min_snps:
        return (
            f"only {called} panel SNPs are called in both; a segment needs "
            f"{params.min_snps}"
        )
    needed = params.hard_match_snps or 0
    most = max(b.called for b in blocks)
    if most < needed:
        return (
            f"too few SNPs are called in both: at most {most} in a "
            f"{params.block_size} base block, where {needed} are needed; use a "
            "denser panel or a larger --segment-block-size"
        )
    return ""


def compare_pairs(
    pairs: Sequence[tuple[str, str]],
    samples: dict[str, SampleCalls],
    panel: Panel,
    params: QcSegmentsParams,
    outdir: Path,
) -> list[PairSegments]:
    """Each pair's segments, in a folder of its own inside a new run folder."""
    params = engine.effective_thresholds(params)
    table = _match_table()
    width = len(str(len(pairs)))
    run = Path(tempfile.mkdtemp(prefix="segments_", dir=outdir))
    results = []
    try:
        for number, (a, b) in enumerate(pairs, 1):
            first, second = samples[a], samples[b]
            if first.codes is None or second.codes is None:
                reasons = tuple(
                    f"{name}: {sample.skipped}"
                    for name, sample in ((a, first), (b, second))
                    if sample.skipped
                )
                results.append(PairSegments(skipped=reasons))
                continue
            blocks, segments = engine.compare_matches(
                panel.layout, table[first.codes, second.codes], panel.lengths, params
            )
            if reason := _too_sparse(blocks, params):
                results.append(PairSegments(skipped=(reason,)))
                continue
            safe = [
                re.sub(r"[^A-Za-z0-9._-]", "_", name)[:_FOLDER_NAME] for name in (a, b)
            ]
            folder = run / "_".join([f"{number:0{width}d}", *safe])
            folder.mkdir()
            saved = engine.save_comparison(
                folder,
                blocks,
                segments,
                layout=panel.layout,
                lengths=panel.lengths,
                params=params,
                block_size_source="setting",
                facts={
                    "sites": str(panel.path),
                    "inputs": [first.facts, second.facts],
                    "panel_ref_disagreement_sites": len(
                        first.ref_disagreements | second.ref_disagreements
                    ),
                    "unresolved_allele_sites": 0,
                },
                pair={"sample_a": a, "sample_b": b},
            )
            results.append(
                PairSegments(saved, saved.table.relative_to(outdir).as_posix())
            )
    except BaseException:
        shutil.rmtree(run, ignore_errors=True)
        raise
    if not any(run.iterdir()):
        run.rmdir()
    skipped = sum(1 for r in results if r.saved is None)
    if skipped:
        warn(
            "segments_skipped",
            f"Shared segments weren't compared for {skipped} of {len(results)} "
            "pairs. The segments_skipped column of the pairs table says why.",
            skipped=skipped,
            pairs=len(results),
        )
    return results


def print_segments(
    pairs: Sequence[tuple[str, str]], results: Sequence[PairSegments]
) -> None:
    """The pairs that share segments, and why any pairs were skipped."""
    compared = [
        (f"{a} / {b}", r.saved)
        for (a, b), r in zip(pairs, results, strict=True)
        if r.saved is not None
    ]
    shown = [(name, saved) for name, saved in compared if saved.segments]
    human_output()
    if shown:
        human_output(
            f"{'Shared segments':<40}{'Count':<8}{'Total Mb':<11}"
            f"{'Total cM':<11}Largest cM"
        )
        for name, saved in shown:
            human_output(
                f"{name:<40}{saved.segments:<8}{saved.total_mb:<11.1f}"
                f"{saved.total_cm:<11.1f}{saved.largest_cm:.1f}"
            )
        human_output("Lengths in cM are linear estimates.")
    if none := len(compared) - len(shown):
        human_output(f"No shared segments: {none} pair{'s' * (none != 1)}.")
    reasons = Counter(reason for r in results for reason in r.skipped)
    for reason, count in reasons.items():
        human_output(
            f"Segments not compared for {count} pair{'s' * (count != 1)}: {reason}"
        )

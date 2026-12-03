"""Select a sample-independent pool for whole-gene target-CNV screening."""

from bisect import bisect_left
from collections import defaultdict
from collections.abc import Mapping
from itertools import pairwise
from random import Random

from wgsextract_cli.commands.genotyping.target_cnv_data import AUTOSOMES, bundled_mask
from wgsextract_cli.core.chromosomes import strip_chr_prefix
from wgsextract_cli.core.panel import Annotations, Locus
from wgsextract_cli.core.utils import UsageError


def select_controls(
    loci: list[Locus],
    notes: Annotations,
    contig_names: Mapping[str, str],
    count: int,
    seed: int,
) -> list[Locus]:
    occupied: dict[str, list[tuple[int, int]]] = defaultdict(list)
    panel_genes = {x.symbol.upper() for x in loci}
    for locus in sorted(set(loci), key=lambda x: (x.chrom, x.start, x.end)):
        if len(notes.loci[locus.symbol.upper()]) != 1:
            raise UsageError(
                f"--control-pool requires a unique RefSeq locus for {locus.symbol}."
            )
        occupied[locus.chrom].append((locus.start, locus.end))
    for chrom, spans in occupied.items():
        for (_, end), (start, _) in pairwise(spans):
            if end > start:
                raise UsageError(
                    f"Panel targets overlap at {chrom}:{start}; --control-pool "
                    "requires non-overlapping targets. Use --no-merge alone to keep both spans."
                )

    autosomes = {f"chr{n}" for n in AUTOSOMES} & contig_names.keys()
    mask = bundled_mask(notes.build)
    candidates = []
    for symbol in sorted(notes.loci.keys() - panel_genes):
        records = notes.loci[symbol]
        if len(records) != 1:
            continue
        (locus,) = records
        gene = notes.genes[symbol]
        if (
            locus.chrom in autosomes
            and gene.biotype == "protein_coding"
            and gene.cds_bp
            and (notes.build != "hg38" or gene.cds_basis == "mane_select")
            and not mask.overlaps(strip_chr_prefix(locus.chrom), locus.start, locus.end)
        ):
            candidates.append(locus)

    Random(seed).shuffle(candidates)
    controls = []
    for locus in candidates:
        spans = occupied[locus.chrom]
        span = (locus.start, locus.end)
        i = bisect_left(spans, span)
        if (i and spans[i - 1][1] > locus.start) or (
            i < len(spans) and spans[i][0] < locus.end
        ):
            continue
        spans.insert(i, span)
        controls.append(locus)
        if len(controls) == count:
            return controls
    raise UsageError(
        f"--control-pool requested {count} controls, but seed {seed} found only "
        f"{len(controls)} eligible non-overlapping genes. Request fewer controls."
    )

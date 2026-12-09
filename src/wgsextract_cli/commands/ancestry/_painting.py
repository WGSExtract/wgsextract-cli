"""`ancestry admixture --paint`: chromosome painting (core/painting.py) of
the sample, its segment table, metrics and karyogram card section.

Whole genomes paint at the base reference's LD-pruned sites. Chip-density
inputs, which cover only a fraction of those, paint at the chip reference's
sites (ancestry_reference.PaintingReference) when it is installed, with each
site's emission tempered for linkage disequilibrium.

The card frame allows inline styles but no scripts, so the karyogram is
``div`` elements placed by inline percentages, like the share bars.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from html import escape
from pathlib import Path
from typing import TYPE_CHECKING, Final

import numpy as np

from wgsextract_cli.core import ancestry, ancestry_reference, painting
from wgsextract_cli.core.atomic_output import atomic_output
from wgsextract_cli.core.results import current_result, human_output

if TYPE_CHECKING:
    from .admixture import Genotypes

CONTINENTAL: Final = "continental"
REGIONS: Final = "regions"
CHOICES: Final = (CONTINENTAL, REGIONS)
# Inputs covering less than this share of the base sites are chip-density:
# whole genomes cover over 90%, chips 12-20%.
CHIP_DENSITY: Final = 0.5
# Segments below this mean posterior are drawn faded.
CONFIDENT: Final = 0.9
_SLUG: Final = re.compile(r"[^a-z0-9]+")
# The regions' gnomAD genetic regions, as continental painting names them.
CONTINENT_NAMES: Final = {
    "AFR": "Sub-Saharan African",
    "MID": "Middle Eastern and North African",
    "EUR": "European",
    "CSA": "Central and South Asian",
    "EAS": "East Asian",
    "AMR": "Indigenous American",
    "OCE": "Oceanian",
}
# Categorical colours for the painted components, in order of painted share.
_COLOURS: Final = (
    "#4e79a7", "#f28e2b", "#59a14f", "#e15759", "#b07aa1", "#76b7b2",
    "#edc948", "#9c755f", "#ff9da7", "#bab0ac", "#1f77b4", "#8c564b",
)  # fmt: skip


def continental_groups(
    regions: ancestry_reference.RegionalReference,
    frequencies: np.ndarray | None = None,
) -> tuple[np.ndarray, list[ancestry_reference.Component]]:
    """Supervised continental groups: each gnomAD genetic region's frequencies,
    the sample-weighted mean of its regions', with those regions as its
    populations. Painting uses these, not the K=7 components: those are
    unsupervised, so a population can carry several of them along its whole
    genome (reference Europeans carry about a quarter "Middle Eastern"), which
    a painting would show as noise. ``frequencies`` replaces the regions'
    own (the chip reference's, which has the same columns)."""
    p = regions.frequencies() if frequencies is None else frequencies
    groups: dict[str, list[tuple[int, ancestry_reference.Component, float]]] = {}
    for j, c in enumerate(regions.components()):
        groups.setdefault(c.region, []).append((j, c, sum(c.top_populations.values())))
    columns, components = [], []
    for code, members in groups.items():
        weights = np.array([w for _, _, w in members])
        columns.append(p[:, [j for j, _, _ in members]] @ (weights / weights.sum()))
        components.append(
            ancestry_reference.Component(
                CONTINENT_NAMES.get(code, code),
                code,
                {c.name: w for _, c, w in members},
            )
        )
    return np.stack(columns, axis=1), components


def paint_sample(
    view: str,
    genotypes: Genotypes,
    reference: ancestry_reference.SiteReference,
    frequencies: np.ndarray,
    proportions: np.ndarray,
    temper: float = 1.0,
) -> painting.Painting:
    """Paint the sample's sites with ``frequencies`` (all reference rows by
    the view's components), with its global ``proportions`` as the prior."""
    sites = reference.sites(genotypes.build)
    chrom = np.zeros(len(frequencies), dtype=np.int64)
    pos = np.zeros(len(frequencies), dtype=np.int64)
    chrom[sites.index] = sites.chrom
    pos[sites.index] = sites.pos
    rows = genotypes.rows
    logging.info(f"Painting the chromosomes ({view}) from {len(rows):,} sites...")
    return painting.paint(
        frequencies[rows],
        genotypes.likelihoods,
        chrom[rows],
        pos[rows],
        proportions,
        temper=temper,
    )


def write_segments(
    path: Path,
    result: painting.Painting,
    components: Sequence[ancestry_reference.Component],
) -> None:
    with (
        atomic_output(path) as staged,
        open(staged, "w", encoding="utf-8", newline="\n") as f,
    ):
        f.write("chromosome\tstart\tend\tsites\tcopy_1\tcopy_2\tposterior\n")
        for s in result.segments:
            f.write(
                f"{s.chrom}\t{s.start}\t{s.end}\t{s.sites}\t{components[s.first].name}\t"
                f"{components[s.second].name}\t{s.posterior:.3f}\n"
            )


def metrics(
    view: str,
    result: painting.Painting,
    components: Sequence[ancestry_reference.Component],
    sites: str = "base",
) -> dict[str, float | int | str]:
    out: dict[str, float | int | str] = {
        "ancestry_painting_view": view,
        "ancestry_painting_reference": sites,
        "ancestry_painting_sites": result.sites,
        "ancestry_painting_segments": len(result.segments),
        "ancestry_painting_generations": result.generations,
        "ancestry_painting_mean_posterior": round(result.mean_posterior, 4),
        "ancestry_painting_confident_fraction": round(result.confident_fraction, 4),
    }
    for j in result.components:
        name = _SLUG.sub("_", components[j].name.lower()).strip("_")
        out[f"ancestry_painting_{name}"] = round(float(result.shares[j]), 4)
    return out


def report(
    result: painting.Painting, components: Sequence[ancestry_reference.Component]
) -> None:
    human_output(
        f"\nChromosome painting ({len(result.segments):,} segments, "
        f"{result.confident_fraction:.0%} of the painted length at posterior "
        f">= {CONFIDENT:.0%}; the two copies are unphased):"
    )
    for j in np.argsort(-result.shares):
        if result.shares[j] > 0:
            human_output(f"  {components[j].name:<42} {result.shares[j]:6.1%}")


def _colours(result: painting.Painting) -> dict[int, str]:
    ranked = [int(j) for j in np.argsort(-result.shares) if result.shares[j] > 0]
    return {j: _colour(n) for n, j in enumerate(ranked)}


def _colour(n: int) -> str:
    """The palette, then distinct hues a golden angle apart, so the 37
    regions never share a colour."""
    if n < len(_COLOURS):
        return _COLOURS[n]
    return f"hsl({(n - len(_COLOURS)) * 137.508 % 360:.0f},55%,50%)"


def card_html(
    view: str,
    result: painting.Painting,
    components: Sequence[ancestry_reference.Component],
) -> str:
    """The karyogram section: two tracks per autosome, one per chromosome
    copy, scaled to chromosome 1's painted span."""
    colours = _colours(result)
    by_chrom: dict[int, list[painting.Segment]] = {}
    for s in result.segments:
        by_chrom.setdefault(s.chrom, []).append(s)
    longest = max(segs[-1].end for segs in by_chrom.values())
    rows = []
    for chrom, segs in sorted(by_chrom.items()):
        span = segs[-1].end / longest * 100
        tracks = []
        for copy in (0, 1):
            bars = []
            for s in segs:
                component = s.first if copy == 0 else s.second
                left = s.start / segs[-1].end * 100
                width = max((s.end - s.start) / segs[-1].end * 100, 0.15)
                faded = ";opacity:0.45" if s.posterior < CONFIDENT else ""
                bars.append(
                    f'<div title="{escape(components[component].name)} '
                    f'{s.start:,}-{s.end:,} ({s.posterior:.0%})" '
                    f'style="position:absolute;top:0;bottom:0;left:{left:.2f}%;'
                    f'width:{width:.2f}%;background:{colours[component]}{faded}"></div>'
                )
            tracks.append(
                '<div style="position:relative;height:9px;margin:1px 0;'
                f'background:var(--muted-bg,#e5e5e5);border-radius:3px;overflow:hidden;width:{span:.1f}%">'
                f"{''.join(bars)}</div>"
            )
        rows.append(
            f'<div style="display:flex;align-items:center;gap:8px;margin:3px 0">'
            f'<span class="muted" style="width:2.5em;text-align:right">{chrom}</span>'
            f'<div style="flex:1">{"".join(tracks)}</div></div>'
        )
    legend = "".join(
        f'<span style="display:inline-flex;align-items:center;gap:4px;margin-right:12px">'
        f'<span style="width:10px;height:10px;border-radius:2px;background:{colour}"></span>'
        f"{escape(components[j].name)} {result.shares[j]:.1%}</span>"
        for j, colour in colours.items()
    )
    title = "Regions" if view == REGIONS else "Continental"
    return (
        f"<section><h2>Chromosome painting: {escape(title)}</h2>"
        '<p class="muted-note">Each autosome has two tracks, one per copy. The '
        "input isn't phased, so a track is not one parent's chromosome: where "
        "the copies differ, which colour sits on which track is arbitrary. "
        f"Faded stretches have a posterior below {CONFIDENT:.0%}. "
        f"{result.confident_fraction:.0%} of the painted length is confident; "
        f"T={result.generations:g} generations since admixture fitted best.</p>"
        f"<p>{legend}</p>{''.join(rows)}</section>"
    )


def chip_density(genotypes: Genotypes) -> bool:
    """Whether the input covers too few of the base sites to paint with."""
    return len(genotypes.rows) < CHIP_DENSITY * genotypes.sites_available


def run(
    view: str,
    genotypes: Genotypes,
    reference: ancestry_reference.AncestryReference,
    regions: ancestry_reference.RegionalReference,
    regional: ancestry.Projection,
    path: Path,
    chip: tuple[ancestry_reference.PaintingReference, Genotypes] | None = None,
) -> str:
    """Paint with the supervised groups of the regional view (``regional``
    is the sample's fit to its regions), write the segment table at
    ``path``, record its metrics and return the card section. ``chip`` is
    the chip reference and the sample's genotypes at its sites: painting
    uses them, and the global shares still come from the base sites."""
    if view == REGIONS:
        frequencies, components = regions.frequencies(), regions.components()
        proportions = regional.proportions
    else:
        frequencies, components = continental_groups(regions)
        proportions = ancestry.project(
            frequencies[genotypes.rows], genotypes.likelihoods, bootstrap=0
        ).proportions
    if chip is None:
        result = paint_sample(view, genotypes, reference, frequencies, proportions)
        sites = "base"
    else:
        dense, dense_genotypes = chip
        dense_frequencies = (
            dense.frequencies()
            if view == REGIONS
            else continental_groups(regions, dense.frequencies())[0]
        )
        result = paint_sample(
            view, dense_genotypes, dense, dense_frequencies, proportions, dense.temper
        )
        sites = "chip"
    write_segments(path, result, components)
    current = current_result()
    current.add_output(path, "ancestry_painting", kind="tsv")
    current.add_metrics(**metrics(view, result, components, sites))
    report(result, components)
    return card_html(view, result, components)

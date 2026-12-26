"""The bundled sex-averaged genetic map (assets/genetic_map/README.md)."""

from __future__ import annotations

import csv
from bisect import bisect_right
from dataclasses import dataclass
from importlib import resources

from wgsextract_cli.core.builds import canonical_build
from wgsextract_cli.core.chromosomes import chromosome_name
from wgsextract_cli.core.utils import WGSExtractError

ASSETS = "assets/genetic_map"
SOURCE = (
    "deCODE sex-averaged crossover map (Palsson et al. 2025, "
    "doi:10.5281/zenodo.14025565, CC BY 4.0)"
)

Points = tuple[tuple[int, ...], tuple[float, ...]]


@dataclass(frozen=True)
class GeneticMap:
    """Cumulative cM at increasing positions, by bare chromosome name. A
    position counts the bases to its left."""

    build: str
    chromosomes: dict[str, Points]

    def cm_at(self, chromosome: str, position: int) -> float:
        """Interpolated between points; flat beyond the first and last."""
        positions, cms = self.chromosomes[chromosome_name(chromosome, prefixed=False)]
        i = bisect_right(positions, position)
        if i == 0:
            return cms[0]
        if i == len(positions):
            return cms[-1]
        share = (position - positions[i - 1]) / (positions[i] - positions[i - 1])
        return cms[i - 1] + (cms[i] - cms[i - 1]) * share

    def length_cm(self, chromosome: str, start: int, end: int) -> float:
        """Of the 1-based inclusive interval ``start``-``end``."""
        return self.cm_at(chromosome, end) - self.cm_at(chromosome, start - 1)


def parse_genetic_map(text: str, build: str) -> GeneticMap:
    rows: dict[str, list[tuple[int, float]]] = {}
    lines = (line for line in text.splitlines() if not line.startswith("#"))
    for row in csv.DictReader(lines, delimiter="\t"):
        points = rows.setdefault(row["chromosome"], [])
        point = int(row["position"]), float(row["cm"])
        if points and (point[0] <= points[-1][0] or point[1] < points[-1][1]):
            raise WGSExtractError(
                f"The {build} genetic map runs backwards at "
                f"{row['chromosome']}:{point[0]}."
            )
        points.append(point)
    return GeneticMap(
        build,
        {
            name: (tuple(p for p, _ in points), tuple(c for _, c in points))
            for name, points in rows.items()
        },
    )


def bundled_genetic_map(build: str | None) -> GeneticMap | None:
    """The map for ``build``, or None when none is bundled for it."""
    canonical = canonical_build(build)
    asset = resources.files("wgsextract_cli").joinpath(f"{ASSETS}/{canonical}.tsv")
    if canonical is None or not asset.is_file():
        return None
    return parse_genetic_map(asset.read_text(encoding="utf-8"), canonical)

"""Regenerate src/wgsextract_cli/assets/genetic_map/{hg38,hg19,t2t}.tsv.

deCODE's maternal and paternal crossover rates per 1 Mb GRCh38 window
(Halldorsson et al. 2019, redistributed with Palsson et al. 2025, Zenodo
10.5281/zenodo.14025565, CC BY 4.0) are averaged and summed to cumulative cM at
each window edge. For GRCh37 and T2T-CHM13v2.0 the edges are lifted with the
chains reference bootstrap v1 ships; edges that would run backwards on the
target chromosome are dropped, so an inversion is crossed in one step.

    pixi run python scripts/build_genetic_map.py --chains <reference library> \
        --cache out/genetic-map --download
"""

from __future__ import annotations

import argparse
import csv
import gzip
import io
import sys
import zipfile
from bisect import bisect_left, bisect_right
from pathlib import Path
from typing import TYPE_CHECKING

from wgsextract_cli.core.chromosomes import autosome_lengths
from wgsextract_cli.core.liftover_chains import (
    GRCH38_TO_CHM13_CHAIN,
    GRCH38_TO_GRCH37_CHAIN,
    ChainSource,
)

if TYPE_CHECKING or __package__:
    from scripts.maintainer_files import fetch_pinned, sha256_file
else:
    from maintainer_files import fetch_pinned, sha256_file

ASSETS = Path(__file__).resolve().parents[1] / "src/wgsextract_cli/assets/genetic_map"
SOURCE_URL = (
    "https://zenodo.org/records/14025565/files/DecodeGenetics/"
    "PalssonEtAl_Nature_2024-v1.0.0.zip"
)
SOURCE_SHA256 = "844ca8c99ec46ec08f4a62ba895d2af7ed283bb72b67fd4c5cccc41de636b8aa"
WINDOW = 1_000_000
# An edge outside every aligned block moves to the nearest one, at most this far.
MAX_SHIFT = 500_000
CHAINS = {"hg19": GRCH38_TO_GRCH37_CHAIN, "t2t": GRCH38_TO_CHM13_CHAIN}

# Bases to the left of the point, and cumulative cM there.
Point = tuple[int, float]
# Source start, source end and target start of an aligned plus-strand block.
Block = tuple[int, int, int]

HEADER = """\
# Sex-averaged human genetic map, autosomes, {build}.
# position: bases left of the point; cm: cumulative centimorgans there.
# Adapted from Palsson et al. (2025), Complete human recombination maps, data
# https://doi.org/10.5281/zenodo.14025565, CC BY 4.0
# (https://creativecommons.org/licenses/by/4.0/). Changes: see README.md.
"""


def read_rates(text: str) -> dict[str, dict[int, float]]:
    """Crossover rate in cM/Mb by chromosome and window start."""
    rates: dict[str, dict[int, float]] = {}
    lines = (line for line in text.splitlines() if not line.startswith("#"))
    for row in csv.DictReader(lines, delimiter="\t"):
        start = int(row["pos"]) - WINDOW // 2
        rates.setdefault(row["Chr"].removeprefix("chr"), {})[start] = float(
            row["cMperMb"]
        )
    return rates


def cumulative(
    maternal: dict[int, float], paternal: dict[int, float], length: int
) -> list[Point]:
    """The sex-averaged map at every window edge. Windows must be contiguous;
    the last is cut at the chromosome's end, or stops up to half a window short
    of it."""
    starts = sorted(maternal)
    if starts != sorted(paternal) or starts != list(
        range(0, len(starts) * WINDOW, WINDOW)
    ):
        raise SystemExit("the maternal and paternal windows are not contiguous")
    if abs(length - len(starts) * WINDOW) > WINDOW // 2:
        raise SystemExit("the windows do not cover the chromosome")
    points = [(0, 0.0)]
    for start in starts:
        rate = (maternal[start] + paternal[start]) / 2
        end = min(start + WINDOW, length)
        points.append((end, points[-1][1] + rate * (end - start) / 1e6))
    return points


def interpolate(points: list[Point], position: int) -> float:
    i = bisect_right(points, position, key=lambda p: p[0])
    if i == 0 or i == len(points):
        return points[min(i, len(points) - 1)][1]
    (left, low), (right, high) = points[i - 1], points[i]
    return low + (high - low) * (position - left) / (right - left)


def chain_blocks(lines: io.TextIOBase) -> dict[str, list[Block]]:
    """Plus-strand blocks between chromosomes of the same name."""
    blocks: dict[str, list[Block]] = {}
    keep: list[Block] | None = None
    source = target = 0
    for line in lines:
        fields = line.split()
        if not fields or fields[0].startswith("#"):
            continue
        if fields[0] == "chain":
            same = fields[2] == fields[7] and fields[4] == fields[9] == "+"
            name = fields[2].removeprefix("chr")
            keep = blocks.setdefault(name, []) if same else None
            source, target = int(fields[5]), int(fields[10])
            continue
        size = int(fields[0])
        if keep is not None:
            keep.append((source, source + size, target))
        if len(fields) == 3:
            source += size + int(fields[1])
            target += size + int(fields[2])
    for rows in blocks.values():
        rows.sort()
    return blocks


def lift_edge(position: int, blocks: list[Block]) -> tuple[int, int] | None:
    """The nearest aligned source position and its target position."""
    i = bisect_right(blocks, position, key=lambda b: b[0])
    best: tuple[int, int] | None = None
    for start, end, target in blocks[max(0, i - 1) : i + 1]:
        near = min(max(position, start), end)
        if abs(near - position) <= MAX_SHIFT and (
            best is None or abs(near - position) < abs(best[0] - position)
        ):
            best = near, target + near - start
    return best


def longest_increasing(points: list[Point]) -> list[Point]:
    """The longest subsequence whose positions strictly increase."""
    tails: list[int] = []
    tail_index: list[int] = []
    previous: list[int] = []
    for i, (position, _cm) in enumerate(points):
        k = bisect_left(tails, position)
        previous.append(tail_index[k - 1] if k else -1)
        if k == len(tails):
            tails.append(position)
            tail_index.append(i)
        else:
            tails[k], tail_index[k] = position, i
    kept = []
    i = tail_index[-1] if tail_index else -1
    while i >= 0:
        kept.append(points[i])
        i = previous[i]
    return kept[::-1]


def lift(points: list[Point], blocks: list[Block]) -> list[Point]:
    lifted = []
    for position, _cm in points:
        if edge := lift_edge(position, blocks):
            lifted.append((edge[1], interpolate(points, edge[0])))
    return longest_increasing(lifted)


def find_chain(folder: Path, source: ChainSource) -> Path:
    for name in source.all_names():
        path = folder / name
        if path.is_file():
            if sha256_file(path) != source.expected_sha256_for(name):
                raise SystemExit(f"{path} is not the chain bootstrap v1 ships")
            return path
    raise SystemExit(f"{folder / source.name} is missing; install the bootstrap")


def write_map(build: str, table: dict[str, list[Point]], folder: Path) -> None:
    path = folder / f"{build}.tsv"
    with path.open("w", encoding="utf-8", newline="\n") as dest:
        dest.write(HEADER.format(build=build) + "chromosome\tposition\tcm\n")
        for chromosome, points in table.items():
            for position, cm in points:
                dest.write(f"{chromosome}\t{position}\t{cm:.4f}\n")
    total = sum(p[-1][1] - p[0][1] for p in table.values())
    rows = sum(map(len, table.values()))
    print(f"{path.name}: {rows} points, {total:.1f} cM, {sha256_file(path)}")


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--chains", type=Path, required=True)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--download", action="store_true")
    parser.add_argument("--outdir", type=Path, default=ASSETS)
    args = parser.parse_args()
    args.cache.mkdir(parents=True, exist_ok=True)
    archive = fetch_pinned(
        SOURCE_URL, SOURCE_SHA256, args.cache, download=args.download
    )
    with zipfile.ZipFile(archive) as source:
        maternal, paternal = (
            read_rates(
                source.read(
                    next(n for n in source.namelist() if n.endswith(f"maps.{sex}.tsv"))
                ).decode("utf-8")
            )
            for sex in ("mat", "pat")
        )
    lengths = autosome_lengths("hg38")
    assert lengths is not None
    table = {c: cumulative(maternal[c], paternal[c], n) for c, n in lengths.items()}
    write_map("hg38", table, args.outdir)
    for build, chain in CHAINS.items():
        path = find_chain(args.chains, chain)
        opener = gzip.open if path.suffix == ".gz" else open
        with opener(path, "rt", encoding="ascii") as handle:
            blocks = chain_blocks(handle)
        write_map(build, {c: lift(p, blocks[c]) for c, p in table.items()}, args.outdir)
    return 0


if __name__ == "__main__":
    sys.exit(main())

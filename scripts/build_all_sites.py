"""Build the all-sites marker files reference bootstrap v1 ships (#2609).

One sites file per source build the microarray generator calls on
(GRCh37, GRCh38, CHM13 v2.0), in both chromosome spellings (``chr1``/``chrM``
and ``1``/``MT``): the union of every chip template's markers, ID = marker ID.
A template on the build keeps its own positions; one on another build is
lifted with the chains ``scripts/bootstrap_chains.py`` ships (Ensembl between
NCBI36/GRCh37/GRCh38, T2T between CHM13 and GRCh37/GRCh38; NCBI36 reaches
CHM13 through GRCh37). A marker is kept only where a chain places it exactly
once on a primary chromosome. MT keeps its position: every build here, and the
templates, use the rCRS.

Each file is in the microarray target format the CLI calls with (a version
line, then ``#CHROM POS ID`` rows), bgzipped and tabix-indexed; the caller
reads alleles from the input's own reference.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path

from pyliftover import LiftOver

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wgsextract_cli.core.chromosomes import vendor_chrom  # noqa: E402
from wgsextract_cli.core.microarray.all_sites import all_sites_name  # noqa: E402
from wgsextract_cli.core.microarray.formats import (  # noqa: E402
    get_template_format,
)
from wgsextract_cli.core.microarray.targets import _FORMATS  # noqa: E402
from wgsextract_cli.core.microarray.targets import (  # noqa: E402
    _VERSION_LINE as TARGET_VERSION_LINE,
)

FORMATS: tuple[str, ...] = tuple(_FORMATS)
from wgsextract_cli.core.microarray.templates import (  # noqa: E402
    _select_template_root,
    template_rows,
)

BUILDS = ("GRCh37", "GRCh38", "CHM13v2")
_RCRS_LENGTH = 16_569
_ORDER = [*(f"chr{n}" for n in range(1, 23)), "chrX", "chrY", "chrM"]
_PRIMARY = set(_ORDER)
# The shipped chain files (by name) that take a build onto another, in order.
ROUTES: dict[tuple[str, str], tuple[str, ...]] = {
    ("NCBI36", "GRCh37"): ("NCBI36_to_GRCh37.chain.gz",),
    ("GRCh38", "GRCh37"): ("GRCh38_to_GRCh37.chain.gz",),
    ("NCBI36", "GRCh38"): ("NCBI36_to_GRCh38.chain.gz",),
    ("GRCh37", "GRCh38"): ("GRCh37_to_GRCh38.chain.gz",),
    ("GRCh37", "CHM13v2"): ("hg19-chm13v2.chain",),
    ("GRCh38", "CHM13v2"): ("grch38-chm13v2.chain",),
    ("NCBI36", "CHM13v2"): ("NCBI36_to_GRCh37.chain.gz", "hg19-chm13v2.chain"),
}

Site = tuple[str, int]
Lift = Callable[[str, int], Site | None]


def chr_name(chrom: str) -> str | None:
    """``chrN``/``chrM`` for a vendor chromosome name, else None."""
    # Vendors' own numbering: Ancestry's 25 and FTDNA's XY are X's PAR (#2609).
    bare = vendor_chrom(chrom.strip().upper().removeprefix("CHR"))
    bare = "MT" if bare == "M" else bare
    name = "chrM" if bare == "MT" else f"chr{bare}"
    return name if name in _PRIMARY else None


def native_build(name: str) -> str:
    fmt = get_template_format(name)
    native = fmt.get("build") if fmt else None
    return native or "GRCh37"


def template_markers(
    roots: Sequence[Path], formats: Sequence[str] = FORMATS
) -> Iterator[tuple[str, str, Iterator[tuple[str, Site]]]]:
    """Each template's (name, native build, ``(ID, (chrN, pos))`` rows), from
    the first root holding all of its parts."""
    for name in formats:
        fmt = get_template_format(name)
        selected = fmt and _select_template_root([str(r) for r in roots], name, fmt)
        if not selected:
            raise SystemExit(f"Template {name} not found under {roots}")

        def rows(
            name: str = name, paths: list[str] = selected[1]
        ) -> Iterator[tuple[str, Site]]:
            for path in paths:
                for rsid, chrom, pos in template_rows(name, path):
                    site = chr_name(chrom)
                    if site and pos.isdigit() and int(pos) > 0:
                        yield rsid, (site, int(pos))

        yield name, native_build(name), rows()


def chain_lift(paths: Sequence[Path]) -> Lift:
    """Lift through each chain in turn; None unless every step places the site
    exactly once on a primary chromosome."""
    lifters = [LiftOver(str(path)) for path in paths]

    def lift(chrom: str, pos: int) -> Site | None:
        for lifter in lifters:
            hits = {
                (h[0], h[1]) for h in lifter.convert_coordinate(chrom, pos - 1) or ()
            }
            if len(hits) != 1:
                return None
            chrom, zero = hits.pop()
            if chrom not in _PRIMARY or chrom == "chrM":
                return None
            pos = zero + 1
        return chrom, pos

    return lift


def all_sites(
    templates: Iterator[tuple[str, str, Iterator[tuple[str, Site]]]],
    build: str,
    lifts: Mapping[str, Lift],
) -> tuple[dict[Site, str], Counter[str]]:
    """``{(chrN, pos): ID}`` on ``build``; the first ID named at a site wins
    (tellmeGen's ``.`` gives way to any other). Counts per template of markers
    lost to lifting."""
    markers: dict[Site, str] = {}
    lost: Counter[str] = Counter()
    for name, source, rows in templates:
        lift = None if source == build else lifts[source]
        for rsid, (chrom, pos) in rows:
            if chrom == "chrM":
                if pos > _RCRS_LENGTH:
                    continue
                site: Site | None = (chrom, pos)
            elif lift is None:
                site = (chrom, pos)
            else:
                site = lift(chrom, pos)
            if site is None:
                lost[name] += 1
            elif markers.get(site, ".") == ".":
                markers[site] = rsid
    for site, rsid in markers.items():
        if rsid == ".":
            markers[site] = f"{site[0]}_{site[1]}"
    return markers, lost


def tab_text(markers: Mapping[Site, str], prefixed: bool) -> str:
    def name(chrom: str) -> str:
        if prefixed:
            return chrom
        return "MT" if chrom == "chrM" else chrom[3:]

    lines = [TARGET_VERSION_LINE.rstrip("\n"), "#CHROM\tPOS\tID"]
    rank = {c: i for i, c in enumerate(_ORDER)}
    for (chrom, pos), rsid in sorted(
        markers.items(), key=lambda m: (rank[m[0][0]], m[0][1])
    ):
        lines.append(f"{name(chrom)}\t{pos}\t{rsid}")
    return "\n".join(lines) + "\n"


def file_name(build: str, prefixed: bool) -> str:
    """The shipped file for ``build`` and naming style (core/microarray/all_sites.py)."""
    return all_sites_name(build, prefixed)


def write_tab(text: str, out: Path) -> None:
    """bgzip and tabix-index ``text`` to ``out`` (+ ``.tbi``)."""
    plain = out.with_suffix("")
    plain.write_text(text, encoding="utf-8", newline="\n")
    try:
        subprocess.run(["bgzip", "-f", str(plain)], check=True)
        subprocess.run(
            ["tabix", "-f", "-s", "1", "-b", "2", "-e", "2", str(out)], check=True
        )
    finally:
        plain.unlink(missing_ok=True)


def build(roots: Sequence[Path], chains: Path, output: Path) -> list[Path]:
    output.mkdir(parents=True, exist_ok=True)
    written = []
    for target in BUILDS:
        lifts = {
            source: chain_lift([chains / name for name in names])
            for (source, dest), names in ROUTES.items()
            if dest == target
        }
        markers, lost = all_sites(template_markers(roots), target, lifts)
        print(f"{target}: {len(markers)} sites; lost to lifting: {dict(lost)}")
        for prefixed in (True, False):
            out = output / file_name(target, prefixed)
            write_tab(tab_text(markers, prefixed), out)
            written += [out, out.with_name(out.name + ".tbi")]
    return written


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--templates",
        type=Path,
        action="append",
        required=True,
        help="raw_file_templates roots, first wins (repeatable)",
    )
    parser.add_argument("--chains", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    build(args.templates, args.chains, args.output)


if __name__ == "__main__":
    main(sys.argv[1:])

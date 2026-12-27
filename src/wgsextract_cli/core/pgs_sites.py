"""The union of requested score positions, with per-score membership on disk."""

from __future__ import annotations

__lazy_modules__ = ["sqlite3"]

from array import array
from collections.abc import Iterable
from pathlib import Path
from sqlite3 import Connection

from wgsextract_cli.core.chromosomes import accession_chromosome, strip_chr_prefix
from wgsextract_cli.core.operation_signals import checkpoint
from wgsextract_cli.core.variant_files import (
    vcf_header_chromosomes,
    vcf_index_chromosomes,
)


def load(
    db: Connection, scores: Iterable[Iterable[tuple[str, int]]]
) -> dict[str, array[int]]:
    db.execute(
        "CREATE TABLE score_sites (chrom TEXT, pos INTEGER, score INTEGER, "
        "PRIMARY KEY (chrom, pos, score)) WITHOUT ROWID"
    )
    for score, sites in enumerate(scores):
        db.executemany(
            "INSERT OR IGNORE INTO score_sites VALUES (?,?,?)",
            ((chrom, pos, score) for chrom, pos in sites),
        )
    db.commit()
    positions: dict[str, array[int]] = {}
    for n, (chrom, pos) in enumerate(
        db.execute("SELECT DISTINCT chrom,pos FROM score_sites ORDER BY chrom,pos")
    ):
        if n % 10000 == 0:
            checkpoint()
        if chrom not in positions:
            positions[chrom] = array("q")
        positions[chrom].append(pos)
    return positions


def region_args(
    vcf: Path,
    work: Path,
    positions: dict[str, array[int]],
    header: str,
    *,
    declared_gvcf: bool,
) -> list[str]:
    # GVCFs without a declaration are recognized by records even at unscored
    # loci. Also stream if HTSlib cannot reliably use END for record overlaps.
    if (
        not declared_gvcf
        or "\n##INFO=<ID=END,Number=1,Type=Integer," not in header
        or not any(Path(f"{vcf}{suffix}").is_file() for suffix in (".csi", ".tbi"))
    ):
        return []
    # Records keep the file's own names, which may be accessions. The header
    # need not declare them all, so the index is read too.
    names: dict[str, list[str]] = {c: [c, f"chr{c}"] for c in positions}
    for name in {*vcf_header_chromosomes(header), *vcf_index_chromosomes(vcf)}:
        if accession_chromosome(name) and (c := strip_chr_prefix(name)) in names:
            names[c].append(name)
    path = work / "pgs-regions.tsv"
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        for chrom, sites in positions.items():
            checkpoint()
            for name in names[chrom]:
                stream.writelines(f"{name}\t{pos}\t{pos}\n" for pos in sites)
    # Record overlap, not POS overlap: a deletion or reference block can
    # start before a scoring site and still determine the call at that site.
    return ["-R", str(path), "--regions-overlap", "1"]

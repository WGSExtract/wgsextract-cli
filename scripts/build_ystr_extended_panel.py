"""Build the opt-in HipSTR Y-STR subset; never changes the legacy panel.

Uses the pinned annotated HipSTR table and local indexed reference FASTAs.
Missing source tables require --download; no sample data is used or sent.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
from itertools import pairwise
from pathlib import Path

from scripts.build_ystr_panel import SOURCES, Core, chrom_seq, fetch, widen, y_contig
from wgsextract_cli.ydna.ystr.locations import KMER, locate, locate_all
from wgsextract_cli.ydna.ystr.panel import DATA

# Unsplit single-copy cores only, including the substitution-interrupted cores
# below. Split compound and multicopy families wait for separate qualification;
# these counts are not vendor-calibrated alleles.
SUBSET = (
    "DYS453",
    "DYS579",
    "DYS536",
    "DYS554",
    "DYS478",
    "DYS629",
    "DYS488",
    "DYS569",
    "DYS545",
    "DYS480",
    # Second batch: pure tandem cores with one placement on every build.
    "DYS530",
    "DYS581",
    "DYS621",
    "DYS559",
    "DYS583",
    "DYS567",
    "DYS595",
    "DYS574",
    "DYS491",
    "DYS499",
    "DYS508",
    "DYS476",
    "DYS620",
    "DYS539",
    "DYS577",
    "DYS538",
    "DYS642",
    "DYS489",
    "DYS584",
    "DYS573",
    "DYS618",
    "DYS477",
    "DYS580",
    # Third batch: integer-length cores with substitution-only interruptions.
    "DYS613",
    "DYS616",
    "DYS615",
    "DYS631",
    "DYS473",
    "DYS512",
    "DYS475",
    "DYS588",
    "DYS585",
    # Fourth batch (design tranche C1): single-row cores with motif blocks,
    # counted like the interrupted cores, plus the pure DYS526a core.
    "DYS502",
    "DYS558",
    "DYS633",
    "DYS637",
    "DYS526a",
)

# Count every period-sized unit, including substituted units, as one HipSTR
# core unit. No interruption is trimmed and no vendor offset is inferred.
INTERRUPTED_MOTIFS = {
    "DYS613": "ATG",
    "DYS616": "TAT",
    "DYS615": "TTG",
    "DYS631": "AATA",
    "DYS473": "AAT",
    "DYS512": "AGAT",
    "DYS475": "TAA",
    "DYS588": "GCATT",
    "DYS585": "TTATG",
    "DYS502": "CAT",
    "DYS558": "TTTA",
    "DYS633": "AAAT",
    "DYS637": "ACAT",
}

# Ceiling for widened tracts, leaving room for expanded alleles in 150-bp reads.
MAX_WIDENED_BP = 95


class LocusDropped(ValueError):
    """A candidate part lacks exactly one placement on a build; drop the locus."""


def qualify_parts(
    name: str, parts: list[tuple[Core, int]], refs: dict[str, str]
) -> tuple[list[tuple[int, int]], dict[str, list[tuple[int, int, str]]]]:
    """Apply the selection rule and return widened hg38 tracts and placements.

    Every part needs an integer HipSTR count, all parts share one period, each
    widened part is at most MAX_WIDENED_BP and widened parts do not overlap.
    Each part must place exactly once on every build, counting every homologous
    placement across all anchor lengths and strands; otherwise LocusDropped.
    """
    periods = sorted({period for _, period in parts})
    if len(periods) != 1:
        raise ValueError(f"{name}: parts have mixed periods {periods}")
    for core, _ in parts:
        if not float(core.copies or 0).is_integer():
            raise ValueError(f"{name}: non-integer HipSTR count {core.copies}")
    ref38 = refs["hg38"]
    widened = [widen(ref38, core, period) for core, period in parts]
    for s, e in widened:
        if e - s > MAX_WIDENED_BP:
            raise ValueError(
                f"{name}: widened tract of {e - s} bp exceeds {MAX_WIDENED_BP} bp"
            )
    for (_, previous_end), (start, _) in pairwise(sorted(widened)):
        if start < previous_end:
            raise ValueError(f"{name}: widened parts overlap")
    placements: dict[str, list[tuple[int, int, str]]] = {}
    for build, ref in refs.items():
        placements[build] = []
        for index, (s, e) in enumerate(widened, 1):
            placement = locate(ref38, s, e, ref)
            homologous = locate_all(ref38, s, e, ref)
            if placement is None or homologous != [placement]:
                raise LocusDropped(
                    f"{name}: part {index} has {len(homologous)} homologous"
                    f" placements in {build}, not one unique placement"
                )
            placements[build].append(placement)
    return widened, placements


def build_panel(table: Path, refs: dict[str, str], output: Path) -> None:
    source = SOURCES["hipstr_hg38"]
    if hashlib.sha256(table.read_bytes()).hexdigest() != source["sha256"]:
        raise ValueError("HipSTR annotated table does not match pinned SHA-256")
    cores = {}
    for line in table.read_text(encoding="utf-8").splitlines():
        chrom, start, end, period_text, count, name = line.split("\t")[:6]
        if chrom == "chrY" and name in SUBSET:
            if name in cores:
                raise ValueError(f"{name}: expected one HipSTR core row")
            # Unlike ordinary BED, this annotated fixed table is 1-based inclusive.
            cores[name] = (
                Core(int(start), int(end), "HipSTR-references", float(count)),
                int(period_text),
            )
    marker_rows, locus_rows = [], []
    per_locus: dict[str, dict[str, object]] = {}
    dropped: dict[str, str] = {}
    ref38 = refs["hg38"]
    for name in SUBSET:
        core, period = cores[name]
        try:
            ((s, e),), placements = qualify_parts(name, [(core, period)], refs)
        except LocusDropped as error:
            dropped[name] = str(error)
            continue
        interruption = {}
        if name in INTERRUPTED_MOTIFS:
            motif = INTERRUPTED_MOTIFS[name]
            sequence = ref38[core.start - 1 : core.end]
            if len(motif) != period or len(sequence) != period * int(core.copies or 0):
                raise ValueError(f"{name}: expected an integer-length interrupted core")
            units = [sequence[i : i + period] for i in range(0, len(sequence), period)]
            interruption = {
                "motif": motif,
                "core_units": len(units),
                "interrupted_units": [
                    {"unit_index": i, "sequence": unit}
                    for i, unit in enumerate(units, 1)
                    if unit != motif
                ],
                "counting_rule": "Count each period-sized unit, including substitutions, as one; add the spanning tract length difference from hg38 divided by period. No interruption is trimmed.",
            }
        marker_rows.append(
            {
                "marker": name,
                "group": name,
                "ftdna_order": "",
                "ftdna_panel": "",
                "kits": "",
                "period": period,
                "kind": "single",
                "hg38_value": int(core.copies or 0),
                "value_source": (
                    "unverified: HipSTR interrupted core repeat count (not FTDNA, YFull or NIST calibrated)"
                    if interruption
                    else "unverified: HipSTR core repeat count (not FTDNA, YFull or NIST calibrated)"
                ),
                "note": (
                    "Uncalibrated HipSTR core count including substituted units; requires a read spanning both flanks."
                    if interruption
                    else "Uncalibrated HipSTR core count; requires a read spanning both flanks."
                ),
                "ftdna_minus_nist": 0,
            }
        )
        per_locus[name] = {
            "source": "hipstr_hg38",
            "source_locus": name,
            "license": "MIT",
            "core_start": core.start,
            "core_end": core.end,
            "convention_status": "unverified",
            "read_requirement": "short_read",
            "minimum_reference_span_bp": e - s + 2 * KMER,
        }
        if interruption:
            per_locus[name]["interruption"] = interruption
        for build, ref in refs.items():
            ((bs, be, strand),) = placements[build]
            locus_rows.append(
                {
                    "group": name,
                    "part": 1,
                    "build": build,
                    "start": bs + 1,
                    "end": be,
                    "left": ref[bs - KMER : bs],
                    "right": ref[be : be + KMER],
                    "ref_length": be - bs,
                    "hg38_length": e - s,
                    "copy_value": "",
                    "core_source": "HipSTR-references",
                    "trim_boundary": "",
                    "strand": strand,
                }
            )
    if not marker_rows:
        # Refuse before opening any output so an existing panel stays intact.
        reasons = "; ".join(dropped.values())
        raise ValueError(f"every candidate locus was dropped: {reasons}")
    output.mkdir(parents=True, exist_ok=True)
    for filename, rows in (("markers.tsv", marker_rows), ("loci.tsv", locus_rows)):
        with (output / filename).open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(
                handle, fieldnames=list(rows[0]), delimiter="\t", lineterminator="\n"
            )
            writer.writeheader()
            writer.writerows(rows)
    meta = {
        "generator": "scripts/build_ystr_extended_panel.py",
        "kmer": KMER,
        "sources": {"hipstr_hg38": source},
        "loci": per_locus,
        "dropped_loci": dropped,
        "references": {
            build: {"chrY_sha256": hashlib.sha256(ref.encode()).hexdigest()}
            for build, ref in refs.items()
        },
    }
    (output / "provenance.json").write_text(
        json.dumps(meta, indent=2) + "\n", encoding="utf-8", newline="\n"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for build in ("hg38", "hg19", "t2t"):
        parser.add_argument(f"--{build}", required=True)
    parser.add_argument("--cache", type=Path, default=Path("tmp/ystr-sources"))
    parser.add_argument("--out", type=Path, default=DATA / "extended")
    parser.add_argument(
        "--download",
        action="store_true",
        help="Fetch the public HipSTR table; no sample data is sent.",
    )
    args = parser.parse_args()
    args.cache.mkdir(parents=True, exist_ok=True)
    src = SOURCES["hipstr_hg38"]
    table = fetch(
        src["url"],
        args.cache / "all_annot_markers.hg38.fixed.bed",
        src["sha256"],
        download=args.download,
    )
    refs = {
        build: chrom_seq(getattr(args, build), y_contig(getattr(args, build)))
        for build in ("hg38", "hg19", "t2t")
    }
    build_panel(table, refs, args.out)


if __name__ == "__main__":
    main()

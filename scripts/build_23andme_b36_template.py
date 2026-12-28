"""Rebuild the 23andMe v2 template on Build 36, as 23andMe first delivered it (#2609).

23andMe's v1/v2 chips reported NCBI36 positions; later downloads were
re-exported on GRCh37 with the same marker IDs. The packaged v2 template was
one such GRCh37 re-export. This keeps its marker list and order of IDs and
gives each marker its Build 36 position:

1. the position most openSNP (CC0) Build-36 v2-chip files report for it, else
2. its GRCh37 position lifted with Ensembl's GRCh37_to_NCBI36 chain, as
   ``scripts/bootstrap_chains.py`` ships it (e.g. Y markers absent from
   female files); markers that do not lift are dropped and counted.

Markers that at least ``--min-files`` of those openSNP files report but the
template lacks (a later v2 revision added about 2,400) are added with their
reported position.

A file counts as a Build-36 v2-chip file when its header says build 36, it has
560k-600k rows and at least 95% of its IDs are v2 template IDs. The report
counts how often the lifted and reported positions agree, which checks the
chain against 23andMe's own Build 36 coordinates.

    python scripts/build_23andme_b36_template.py \\
        --opensnp D:/opensnp_datadump --chain out/chains/GRCh37_to_NCBI36.chain.gz \\
        --header-from sample_b36.txt   --body GRCh37_V2.txt.gz
"""

from __future__ import annotations

import argparse
import gzip
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Iterator
from pathlib import Path

from pyliftover import LiftOver

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "src/wgsextract_cli/assets/microarray/raw_file_templates"
OUTPUT = TEMPLATES
_BUILD = re.compile(r"build (\d+)", re.IGNORECASE)
_ORDER = {**{str(n): n for n in range(1, 23)}, "X": 23, "Y": 24, "MT": 25}


def _rows(path: Path) -> Iterator[list[str]]:
    with path.open("rt", encoding="latin-1") as stream:
        for line in stream:
            if line.startswith("#") or not line.strip():
                continue
            fields = line.rstrip("\r\n").split("\t")
            if len(fields) >= 3:
                yield [field.strip().strip('"') for field in fields]


def template_rows(body: Path) -> list[tuple[str, str, int]]:
    """``(rsid, chrom, pos)`` rows of the GRCh37 v2 template body."""
    rows = []
    with gzip.open(body, "rt", encoding="utf-8") as stream:
        for line in stream:
            fields = line.rstrip("\r\n").split("\t")
            if len(fields) >= 3 and fields[2].isdigit():
                rows.append((fields[0], fields[1], int(fields[2])))
    return rows


def build36_v2_files(opensnp: Path, template_ids: set[str]) -> list[Path]:
    """openSNP 23andMe files whose header says build 36 and whose IDs are v2's."""
    chosen = []
    for path in sorted(opensnp.glob("*.23andme.txt")):
        with path.open("rb") as stream:
            head = stream.read(4000).decode("latin-1")
        match = _BUILD.search(head)
        if not match or match.group(1) != "36":
            continue
        ids = {row[0] for row in _rows(path)}
        if 560_000 <= len(ids) <= 600_000 and len(ids & template_ids) >= 0.95 * len(
            ids
        ):
            chosen.append(path)
    return chosen


def consensus(
    files: list[Path], template_ids: set[str], min_files: int
) -> dict[str, tuple[str, int]]:
    """The most reported Build 36 ``(chrom, pos)`` of each template ID, and of
    each other ID at least ``min_files`` files report. Each file contributes
    only its first valid placement for a marker."""
    votes: dict[str, Counter[tuple[str, int]]] = defaultdict(Counter)
    for path in dict.fromkeys(p.resolve() for p in files):
        seen: set[str] = set()
        for row in _rows(path):
            if row[0] not in seen and row[2].isdigit() and row[1] in _ORDER:
                seen.add(row[0])
                votes[row[0]][(row[1], int(row[2]))] += 1
    return {
        rsid: counts.most_common(1)[0][0]
        for rsid, counts in votes.items()
        if rsid in template_ids or counts.total() >= min_files
    }


def build36_rows(
    rows: list[tuple[str, str, int]],
    reported: dict[str, tuple[str, int]],
    lifter: LiftOver,
) -> tuple[list[tuple[str, str, int]], Counter[str]]:
    """The template rows on Build 36, sorted by chromosome and position, and
    counts of where each position came from."""
    tally: Counter[str] = Counter()
    out = []
    for rsid, chrom, pos in rows:
        lifted = None
        if chrom != "MT":
            hits = lifter.convert_coordinate(f"chr{chrom}", pos - 1) or []
            if len(hits) == 1:
                lifted = (hits[0][0].removeprefix("chr"), hits[0][1] + 1)
        if rsid in reported:
            placed = reported[rsid]
            tally["reported"] += 1
            if lifted is not None:
                tally["lift_agrees" if lifted == placed else "lift_differs"] += 1
        elif lifted is not None and lifted[0] in _ORDER:
            placed = lifted
            tally["lifted"] += 1
        else:
            tally["dropped"] += 1
            continue
        out.append((rsid, *placed))
    known = {rsid for rsid, _chrom, _pos in rows}
    for rsid, placed in reported.items():
        if rsid not in known:
            out.append((rsid, *placed))
            tally["added"] += 1
    out.sort(key=lambda row: (_ORDER[row[1]], row[2], row[0]))
    return out, tally


def head_text(sample: Path) -> str:
    """A 23andMe Build 36 file's header comment block."""
    lines = []
    with sample.open("rt", encoding="latin-1") as stream:
        for line in stream:
            if not line.startswith("#"):
                break
            lines.append(line.rstrip("\r\n"))
    text = "\n".join(lines) + "\n"
    if "build 36" not in text:
        raise SystemExit(f"{sample}: header does not name build 36")
    return text


def write_body(rows: list[tuple[str, str, int]], path: Path) -> None:
    text = "".join(f"{rsid}\t{chrom}\t{pos}\n" for rsid, chrom, pos in rows)
    with (
        path.open("wb") as raw,
        gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as packed,
    ):
        packed.write(text.encode("utf-8"))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--opensnp", type=Path, required=True)
    parser.add_argument("--chain", type=Path, required=True)
    parser.add_argument("--header-from", type=Path, required=True)
    parser.add_argument("--min-files", type=int, default=5)
    parser.add_argument(
        "--body", type=Path, required=True, help="the GRCh37 v2 body (bootstrap v0.4.0)"
    )
    parser.add_argument("--output-dir", type=Path, default=OUTPUT)
    args = parser.parse_args(argv)

    rows = template_rows(args.body)
    ids = {rsid for rsid, _chrom, _pos in rows}
    files = build36_v2_files(args.opensnp, ids)
    if not files:
        raise SystemExit(f"No Build-36 23andMe v2 files under {args.opensnp}")
    reported = consensus(files, ids, args.min_files)
    out, tally = build36_rows(rows, reported, LiftOver(str(args.chain)))
    (args.output_dir / "body").mkdir(parents=True, exist_ok=True)
    (args.output_dir / "head").mkdir(parents=True, exist_ok=True)
    write_body(out, args.output_dir / "body/23andMe_V2.txt.gz")
    (args.output_dir / "head/23andMe_V2.txt").write_text(
        head_text(args.header_from), encoding="utf-8", newline="\n"
    )
    print(f"{len(files)} openSNP Build-36 v2 files; {len(rows)} template markers")
    print(f"wrote {len(out)} rows: {dict(tally)}")


if __name__ == "__main__":
    main(sys.argv[1:])

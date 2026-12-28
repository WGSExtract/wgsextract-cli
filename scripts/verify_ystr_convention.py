#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Check `lineage y-str` repeat counts against FamilyTreeDNA Y-STR results.

FTDNA's value minus ours is computed per marker and sample. Across different
men, a marker whose difference is always 0 matches FTDNA's convention; one
whose difference is always the same k is offset by k; one whose difference
varies has a calling problem, not a convention one.

The manifest is a TSV with a header. Relative paths are read from the
manifest's folder.

    sample   man   input           ref         ftdna            ftdna_kit  ystr_tsv  build
    bigy-1   A     A.bigy.cram     hs38.fa     A.y111.csv
    wgs-1    A     A.wgs.cram      hs38.fa     A.y111.csv
    wgs-2    B     B.cram          hs38.fa     project.csv      123456

Required: ``sample``, ``man`` and ``ftdna``; ``input`` (with ``ref`` for CRAM)
or ``ystr_tsv``. ``man`` names the person, so one man's Big Y and WGS count
once. ``ftdna_kit`` picks a row of a multi-kit (project) export.
``ystr_tsv`` uses an existing ``<sample>.ystr.tsv`` instead of running.

    pixi run python scripts/verify_ystr_convention.py manifest.tsv \
        --out out/ystr-convention

Outputs in ``--out``: ``markers.tsv`` (verdict per marker), ``calibration.tsv``
(confirmed verdicts only, no genotypes) and ``samples.tsv`` (every comparison;
it holds genotypes, so keep it private).
"""

from __future__ import annotations

import argparse
import csv
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

from wgsextract_cli.ydna.ystr.panel import Marker, markers

MIN_MEN = 2
MISSING = {"", "-", "0", "null", "n/a", "na", "nc", "?"}
# FTDNA and other sites' spellings of the same markers, after normalising.
ALIASES = {"DYS394": "DYS19", "GATAH4": "YGATAH4", "GATAA10": "YGATAA10"}
ALIASES |= {"GGAAT1B07": "YGGAAT1B07"}
MANIFEST_PATHS = ("input", "ref", "ftdna", "ystr_tsv")


def family(name: str) -> str:
    """The FTDNA column of a marker: copies (DYS385a, b) share one."""
    return name[:-1] if name[-1].islower() else name


@cache
def families() -> dict[str, list[Marker]]:
    """FTDNA-ordered marker families and their copies."""
    out: dict[str, list[Marker]] = {}
    for m in sorted(
        (m for m in markers() if m.ftdna_order is not None),
        key=lambda m: m.ftdna_order or 0,
    ):
        out.setdefault(family(m.name), []).append(m)
    return out


def norm(name: str) -> str:
    key = re.sub(r"[^A-Z0-9]", "", name.upper())
    return ALIASES.get(key, key)


@cache
def family_lookup() -> dict[str, str]:
    lookup = {norm(f): f for f in families()}
    for f, copies in families().items():
        for m in copies:
            lookup.setdefault(norm(m.name), f)
    return lookup


def alleles(text: str) -> list[str] | None:
    """FTDNA cell text as alleles: ``11-14`` is two copies; blank is None."""
    text = text.strip()
    if text.lower() in MISSING:
        return None
    parts = [p.strip() for p in re.split(r"[-,/]", text)]
    if not all(re.fullmatch(r"\d+(\.\d)?", p) for p in parts):
        return None
    return parts


def units(value: str) -> tuple[int, int]:
    whole, _, rest = value.partition(".")
    return int(whole), int(rest or 0)


def _merge(found: dict[str, list[str]], key: str, value: list[str] | None) -> None:
    """Put one cell's alleles under its family; split copy columns are joined."""
    lookup = family_lookup()
    name = lookup.get(norm(key))
    if name is None or value is None:
        return
    whole = norm(key) == norm(name)
    if whole or name not in found:
        found[name] = list(value)
    else:
        found[name] += value


def read_ftdna(path: Path, kit: str = "") -> dict[str, list[str]]:
    """FTDNA values by family from a wide export (marker names in the header
    row, one row per kit) or a long one (one marker and value per row)."""
    with path.open(encoding="utf-8-sig", newline="") as f:
        text = f.read()
    try:
        delimiter = csv.Sniffer().sniff(text[:4096], delimiters=",\t;").delimiter
    except csv.Error:
        delimiter = ","
    rows = [
        r
        for r in csv.reader(text.splitlines(), delimiter=delimiter)
        if any(map(str.strip, r))
    ]
    if not rows:
        raise SystemExit(f"{path}: empty FTDNA export")
    lookup = family_lookup()

    def is_header(row: list[str]) -> bool:
        return sum(norm(c) in lookup for c in row) >= 5

    found: dict[str, list[str]] = {}
    if is_header(rows[0]):
        header, data = rows[0], []
        # Some exports append a second table with its own header: read the first.
        for row in rows[1:]:
            if is_header(row):
                break
            data.append(row)
        if kit:
            data = [r for r in data if kit in (c.strip() for c in r)]
            if not data:
                raise SystemExit(f"{path}: no row has kit {kit!r}")
        if len(data) != 1:
            raise SystemExit(
                f"{path}: {len(data)} kit rows; set ftdna_kit in the manifest"
            )
        for key, cell in zip(header, data[0], strict=False):
            _merge(found, key, alleles(cell))
        return found
    for row in rows:
        if len(row) >= 2:
            _merge(found, row[0], alleles(row[1]))
    if len(found) < 5:
        raise SystemExit(f"{path}: no FTDNA Y-STR markers found")
    return found


def read_calls(path: Path) -> dict[str, list[str] | None]:
    """Our values by family from ``<sample>.ystr.tsv``; None when any copy is
    not called."""
    out: dict[str, list[str] | None] = {}
    with path.open(encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f, delimiter="\t"):
            name = family(row["marker"])
            called = row["status"] == "called" and row["value"]
            if name in out and out[name] is None:
                continue
            out[name] = (out.get(name) or []) + [row["value"]] if called else None
    return out


@dataclass
class Sample:
    sample: str
    man: str
    ftdna: dict[str, list[str]]
    calls: dict[str, list[str] | None]


@dataclass
class Comparison:
    sample: str
    man: str
    marker: str
    ours: list[str] | None
    truth: list[str] | None
    # FTDNA minus ours per copy; None for a copy whose partial repeat differs.
    deltas: list[int | None] = field(default_factory=list)
    note: str = ""


def compare(sample: Sample, name: str) -> Comparison:
    ours, truth = sample.calls.get(name), sample.ftdna.get(name)
    c = Comparison(sample.sample, sample.man, name, ours, truth)
    if ours is None or truth is None:
        return c
    if len(ours) != len(truth):
        c.note = f"{len(truth)} FTDNA copies, {len(ours)} called"
        return c
    # FTDNA lists copies in ascending order; so does the caller, but sort both.
    for a, b in zip(sorted(truth, key=units), sorted(ours, key=units), strict=True):
        (ta, tr), (oa, orest) = units(a), units(b)
        c.deltas.append(ta - oa if tr == orest else None)
    return c


@dataclass
class Verdict:
    marker: str
    panel: str
    source: str
    compared: int = 0
    men: int = 0
    alleles: int = 0
    no_call: int = 0
    no_truth: int = 0
    deltas: str = ""
    verdict: str = ""
    offset: int | None = None
    confidence: str = ""
    notes: list[str] = field(default_factory=list)


def judge(
    name: str, copies: Sequence[Marker], rows: Sequence[Comparison], min_men: int
) -> Verdict:
    v = Verdict(name, copies[0].ftdna_panel, copies[0].value_source)
    tested = [r for r in rows if r.deltas]
    v.compared = len(tested)
    v.no_call = sum(r.truth is not None and r.ours is None for r in rows)
    v.no_truth = sum(r.truth is None for r in rows)
    v.men = len({r.man for r in tested})
    v.alleles = len({tuple(r.truth or ()) for r in tested})
    v.notes += sorted({f"{r.sample}: {r.note}" for r in rows if r.note})
    by_man: dict[str, set[tuple[str, ...]]] = {}
    for r in rows:
        if r.ours is not None:
            by_man.setdefault(r.man, set()).add(tuple(r.ours))
    v.notes += [f"man {m}: samples disagree" for m, s in by_man.items() if len(s) > 1]
    counts = Counter(d for r in tested for d in r.deltas)
    v.deltas = ",".join(
        f"{'?' if d is None else f'{d:+d}'}x{n}"
        for d, n in sorted(counts.items(), key=lambda kv: (kv[0] is None, kv[0] or 0))
    )
    if not tested:
        if all(m.kind == "none" for m in copies):
            v.verdict = "not callable"
        elif v.no_truth == len(rows):
            v.verdict = "no FTDNA value"
        else:
            v.verdict = "not called"
        return v
    if len(counts) > 1 or None in counts:
        v.verdict = "inconsistent"
        return v
    (k,) = counts
    assert k is not None
    v.offset = k
    v.verdict = "match" if k == 0 else f"offset {k:+d}"
    # A shared non-zero difference at one allele could be one repeated miscall.
    enough = v.men >= min_men and (k == 0 or v.alleles >= 2)
    v.confidence = "confirmed" if enough and not v.notes else "weak"
    return v


def read_manifest(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f, delimiter="\t"))
    if not rows:
        raise SystemExit(f"{path}: no samples listed")
    seen: set[str] = set()
    for i, row in enumerate(rows, 2):
        for col in ("sample", "man", "ftdna"):
            if not (row.get(col) or "").strip():
                raise SystemExit(f"{path}:{i}: {col} is required")
        if not (row.get("input") or row.get("ystr_tsv")):
            raise SystemExit(f"{path}:{i}: give input or ystr_tsv")
        if row["sample"] in seen:
            raise SystemExit(f"{path}:{i}: duplicate sample {row['sample']}")
        seen.add(row["sample"])
        for col in MANIFEST_PATHS:
            if (row.get(col) or "").strip():
                row[col] = str((path.parent / row[col].strip()).resolve())
    return rows


def run_ystr(row: dict[str, str], work: Path, rerun: bool) -> Path | None:
    """Run ``lineage y-str --panel Y-111`` once per sample; reuse its table.
    None when the run fails, so one bad file does not stop the others."""
    if row.get("ystr_tsv"):
        return Path(row["ystr_tsv"])
    outdir = work / row["sample"]
    found = sorted((outdir / "ystr").glob("*.ystr.tsv"))
    if found and not rerun:
        return found[0]
    cmd = [sys.executable, "-m", "wgsextract_cli", "lineage", "y-str"]
    cmd += ["--input", row["input"], "--outdir", str(outdir), "--panel", "Y-111"]
    if row.get("ref"):
        cmd += ["--ref", row["ref"]]
    if row.get("build"):
        cmd += ["--build", row["build"]]
    print(f"[{row['sample']}] {' '.join(cmd[3:])}", flush=True)
    if subprocess.run(cmd, check=False).returncode:
        return None
    found = sorted((outdir / "ystr").glob("*.ystr.tsv"))
    return found[0] if found else None


def _write(path: Path, header: Sequence[str], rows: Iterable[Sequence[object]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f, delimiter="\t", lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)


def verify(
    samples: Sequence[Sample], out: Path, min_men: int = MIN_MEN
) -> list[Verdict]:
    out.mkdir(parents=True, exist_ok=True)
    comparisons: list[Comparison] = []
    verdicts: list[Verdict] = []
    for name, copies in families().items():
        rows = [compare(s, name) for s in samples]
        comparisons += rows
        verdicts.append(judge(name, copies, rows, min_men))
    _write(
        out / "samples.tsv",
        ("sample", "man", "marker", "ftdna", "ours", "delta", "note"),
        (
            (
                c.sample,
                c.man,
                c.marker,
                "-".join(c.truth or ()),
                "-".join(c.ours or ()),
                ",".join("?" if d is None else f"{d:+d}" for d in c.deltas),
                c.note,
            )
            for c in comparisons
        ),
    )
    _write(
        out / "markers.tsv",
        (
            "marker",
            "panel",
            "current_source",
            "verdict",
            "offset",
            "confidence",
            "men",
            "samples",
            "ftdna_alleles",
            "deltas",
            "no_call",
            "no_ftdna",
            "notes",
        ),
        (
            (
                v.marker,
                v.panel,
                v.source,
                v.verdict,
                "" if v.offset is None else v.offset,
                v.confidence,
                v.men,
                v.compared,
                v.alleles,
                v.deltas,
                v.no_call,
                v.no_truth,
                "; ".join(v.notes),
            )
            for v in verdicts
        ),
    )
    _write(
        out / "calibration.tsv",
        ("marker", "ftdna_minus_ours", "men", "ftdna_alleles", "current_source"),
        (
            (v.marker, v.offset, v.men, v.alleles, v.source)
            for v in verdicts
            if v.confidence == "confirmed"
        ),
    )
    return verdicts


def summary(verdicts: Sequence[Verdict]) -> str:
    lines = [f"{'Marker':<13}{'Verdict':<16}{'Men':>4}{'Alleles':>8}  Deltas / notes"]
    for v in verdicts:
        label = f"{v.verdict} ({v.confidence})" if v.confidence else v.verdict
        detail = "; ".join([v.deltas, *v.notes]).strip("; ")
        lines.append(f"{v.marker:<13}{label:<16}{v.men:>4}{v.alleles:>8}  {detail}")
    tally = Counter(v.verdict.split()[0] for v in verdicts)
    lines.append(", ".join(f"{k}: {n}" for k, n in sorted(tally.items())))
    unverified = [
        v for v in verdicts if v.source.startswith("unverified") and v.compared
    ]
    lines.append(
        f"Unverified markers now tested: {len(unverified)} "
        f"({sum(v.confidence == 'confirmed' for v in unverified)} confirmed)"
    )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--out", type=Path, default=Path("out/ystr-convention"))
    parser.add_argument(
        "--min-men",
        type=int,
        default=MIN_MEN,
        help="Different men needed to confirm a verdict (default %(default)s).",
    )
    parser.add_argument(
        "--rerun", action="store_true", help="Run y-str even if a table exists."
    )
    args = parser.parse_args(argv)
    samples = []
    failed = []
    for row in read_manifest(args.manifest):
        table = run_ystr(row, args.out / "runs", args.rerun)
        if table is None:
            failed.append(row["sample"])
            continue
        ftdna = read_ftdna(Path(row["ftdna"]), (row.get("ftdna_kit") or "").strip())
        samples.append(Sample(row["sample"], row["man"], ftdna, read_calls(table)))
    verdicts = verify(samples, args.out, args.min_men)
    print(summary(verdicts))
    print(f"\nWritten to {args.out}: markers.tsv, calibration.tsv, samples.tsv")
    if failed:
        print(f"Left out, y-str failed: {', '.join(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

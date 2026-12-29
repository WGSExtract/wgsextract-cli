#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Benchmark `lineage y-str` against public typings of public male genomes.

Two truth sets, both free to use and neither bundled:

- ``ppy23``: capillary PowerPlex Y23 typings of 1000 Genomes men (Wellcome
  Sanger Institute, open access), compared with their 30x NYGC alignments.
  This tests the repeat counts themselves, in the NIST/kit convention.
- ``assembly``: the CHM13v2.0 chrY, which is HG002's own Y chromosome, compared
  with short reads of HG002 and his father HG003. Its alleles come from the
  panel's own tract definitions, so it tests calling at every placed marker,
  not the counting convention.

Only reads near the compared loci are fetched, but CRAM blocks are larger than
that: a full run transfers several GB and keeps under 1 GB. Nothing is
downloaded without ``--download``. An interrupted run resumes.

    pixi run -e dev python -m scripts.benchmark_ystr_lab --download --limit 5
    pixi run -e dev python -m scripts.benchmark_ystr_lab --download --jobs 8

Outputs in ``--out``: ``markers.tsv`` (per-marker agreement and offsets),
``mismatches.tsv`` (every disagreement), ``samples.tsv``, ``report.md`` and
``summary.json``.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import re
import subprocess
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING or __package__:
    from scripts.maintainer_files import fetch_pinned
    from scripts.verify_ystr_convention import family
else:
    from maintainer_files import fetch_pinned
    from verify_ystr_convention import family

from wgsextract_cli.ydna.ystr.panel import Marker, markers, select, tracts

EBI = "https://ftp.1000genomes.ebi.ac.uk/vol1/ftp"
S3 = "https://1000genomes.s3.amazonaws.com"
TYPINGS = (
    f"{EBI}/technical/working/20140107_chrY_str_haplotypes/"
    "YSTRs_PowerPLexY23_1000Y_QA_20130107.txt",
    "67640962d9093e2b1f98e9ac69a4de7433bccfee5a942df841ad16745c17b526",
)
RUN_INDEX = (
    f"{EBI}/data_collections/1000G_2504_high_coverage/"
    "1000G_2504_high_coverage.sequence.index",
    "0ac5fdda0b60b6575b1867827f53e39d723f915b325b10bf023b2dc3d71c08f2",
)
REFERENCE = (
    f"{S3}/technical/reference/GRCh38_reference_genome/"
    "GRCh38_full_analysis_set_plus_decoy_hla.fa"
)
GIAB = (
    "https://storage.googleapis.com/brain-genomics-public/research/sequencing/"
    "grch38/bam/novaseq/wgs_pcr_free/30x/{}.novaseq.pcr-free.30x.dedup.grch38.bam"
)
ASSEMBLY_MEN = ("HG002", "HG003")
# The `lineage y-str` panel that covers each truth set.
PANELS = {"ppy23": "PPY23", "assembly": "all"}
FETCH_ATTEMPTS = 3
PADDING = 1000
# A man whose typing disagrees this often is probably a different person or
# cell line in the two datasets, not a calling problem.
SUSPECT_SHARE = 0.25
SUSPECT_MISMATCHES = 4
MIN_COMPARED = 20
SUPPORT_BINS = ((2, 2), (3, 3), (4, 5), (6, 9), (10, None))

Alleles = tuple[str, ...]


@dataclass(frozen=True)
class Called:
    """One marker family's calls: NIST-convention alleles, or why there are none."""

    alleles: Alleles | None
    status: str
    # Supporting reads of each copy, in the order of ``alleles``.
    support: tuple[int, ...]


@dataclass(frozen=True)
class Comparison:
    truth_set: str
    sample: str
    marker: str
    truth: Alleles
    call: Called
    # Ours minus truth in bases, one per copy; empty when not called.
    deltas: tuple[int, ...] = ()
    # Supporting reads of each scored copy, in the order of ``deltas``.
    support: tuple[int, ...] = ()

    @property
    def matches(self) -> int:
        return self.deltas.count(0)


@dataclass
class MarkerResult:
    truth_set: str
    marker: str
    period: int
    genotypes: int = 0
    not_called: Counter[str] = field(default_factory=Counter)
    deltas: Counter[int] = field(default_factory=Counter)
    called_mean: float | None = None
    not_called_mean: float | None = None

    @property
    def compared(self) -> int:
        return self.deltas.total()

    @property
    def matches(self) -> int:
        return self.deltas[0]

    @property
    def agreement(self) -> float | None:
        return self.matches / self.compared if self.compared else None

    @property
    def verdict(self) -> str:
        """``offset`` is a convention difference; ``leans`` a one-sided error."""
        if self.compared < MIN_COMPARED:
            return "too few" if self.compared else "not called"
        top, count = self.deltas.most_common(1)[0]
        if top and count >= 0.9 * self.compared:
            return f"offset {repeats(top, self.period)}"
        wrong = self.compared - self.matches
        if wrong <= 0.01 * self.compared:
            return "agrees"
        delta, count = max(
            ((d, n) for d, n in self.deltas.items() if d), key=lambda item: item[1]
        )
        if count >= 5 and count >= 0.8 * wrong:
            return f"leans {repeats(delta, self.period)}"
        return "scattered"


def repeats(delta: int, period: int) -> str:
    """A base difference in repeats: ``+1``, ``-2`` or ``+0.2`` (two bases)."""
    units, rest = divmod(abs(delta), period)
    text = f"{units}.{rest}" if rest else str(units)
    return text if not delta else ("+" if delta > 0 else "-") + text


def bases(value: str, period: int) -> int:
    units, _, rest = value.partition(".")
    return int(units) * period + int(rest or 0)


def wilson(matches: int, total: int, z: float = 1.96) -> tuple[float, float]:
    """95% interval of a proportion; stays informative at 100%."""
    p = matches / total
    scale = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / scale
    half = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / scale
    return max(0.0, centre - half), min(1.0, centre + half)


def periods() -> dict[str, int]:
    return {family(m.name): m.period for m in markers(True)}


def read_typings(path: Path) -> tuple[dict[str, dict[str, Alleles]], Counter[str]]:
    """Each man's alleles by marker family, and the cells left out.

    Blank cells are untyped. Cells such as ``10/11`` or ``14(15)`` hold more
    than one possible allele, so they can't be scored.
    """
    lines = path.read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("Population\t"))
    header = [name.strip() for name in lines[start].split("\t")]
    known = periods()
    columns = [
        (i, family(name))
        for i, name in enumerate(header)
        if i > 2 and name and family(name) in known
    ]
    copies = Counter(name for _i, name in columns)
    typed: dict[str, dict[str, Alleles]] = {}
    skipped: Counter[str] = Counter()
    for line in lines[start + 1 :]:
        cells = [cell.strip() for cell in line.split("\t")]
        if len(cells) < 3 or not cells[1]:
            continue
        found: dict[str, list[str]] = defaultdict(list)
        for i, name in columns:
            cell = cells[i] if i < len(cells) else ""
            if re.fullmatch(r"\d+(\.\d)?", cell):
                found[name].append(cell)
            else:
                skipped["ambiguous" if cell else "untyped"] += 1
        typed[cells[1]] = {
            name: tuple(values)
            for name, values in found.items()
            if len(values) == copies[name]
        }
    return typed, skipped


def assembly_alleles() -> dict[str, Alleles]:
    """HG002's NIST-convention alleles from the panel's tracts in CHM13v2.0.

    A marker whose non-STR boundary is trimmed per read (DYS589) is left out:
    the panel records its assembly length with that boundary.
    """
    placed = tracts("t2t", True)
    groups: dict[str, list[Marker]] = defaultdict(list)
    for m in markers(True):
        groups[m.group].append(m)
    found: dict[str, Alleles] = {}
    for group, members in groups.items():
        parts = placed.get(group, ())
        first = members[0]
        if first.kind == "none" or not parts or any(t.trim_boundary for t in parts):
            continue
        changes = [t.end - t.start + 1 - t.hg38_length for t in parts]
        if first.kind == "multicopy":
            if len(parts) != len(members) or any(t.copy_value is None for t in parts):
                continue
            totals = [
                (t.copy_value or 0) * first.period + change
                for t, change in zip(parts, changes, strict=True)
            ]
        elif first.hg38_value is None:
            continue
        else:
            nist = first.hg38_value - first.ftdna_minus_nist
            totals = [nist * first.period + sum(changes)]
        found[family(first.name)] = tuple(
            repeats(total, first.period).lstrip("+") for total in sorted(totals)
        )
    return found


def read_calls(path: Path) -> dict[str, Called]:
    """NIST-convention calls by marker family; extended markers have no NIST
    value, so their own count is used. A family needs every copy called."""
    rows: dict[str, list[dict[str, str]]] = defaultdict(list)
    with path.open(encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f, delimiter="\t"):
            rows[family(row["marker"])].append(row)
    found = {}
    for name, copies in rows.items():
        missing = [r["status"] for r in copies if r["status"] != "called"]
        found[name] = Called(
            None if missing else tuple(r["nist_value"] or r["value"] for r in copies),
            missing[0] if missing else "called",
            tuple(int(r["supporting_reads"]) for r in copies),
        )
    return found


def compare(
    truth_set: str,
    sample: str,
    truth: dict[str, Alleles],
    calls: dict[str, Called],
) -> list[Comparison]:
    known = periods()
    found = []
    for name, expected in truth.items():
        call = calls.get(name)
        if call is None:
            continue
        deltas: tuple[int, ...] = ()
        support: tuple[int, ...] = ()
        if call.alleles is not None:
            ours = sorted(
                (bases(a, known[name]), n)
                for a, n in zip(call.alleles, call.support, strict=True)
            )
            theirs = sorted(bases(a, known[name]) for a in expected)
            deltas = tuple(a - b for (a, _n), b in zip(ours, theirs, strict=True))
            support = tuple(n for _a, n in ours)
        found.append(
            Comparison(truth_set, sample, name, expected, call, deltas, support)
        )
    return found


def suspects(rows: Iterable[Comparison]) -> dict[str, tuple[int, int]]:
    """Men whose typings disagree at too many markers: (mismatches, compared)."""
    tally: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for r in rows:
        tally[r.sample][0] += len(r.deltas) - r.matches
        tally[r.sample][1] += len(r.deltas)
    return {
        sample: (wrong, total)
        for sample, (wrong, total) in sorted(tally.items())
        if wrong >= SUSPECT_MISMATCHES and wrong > SUSPECT_SHARE * total
    }


def _mean_repeats(rows: Sequence[Comparison], period: int) -> float | None:
    values = [bases(a, period) / period for r in rows for a in r.truth]
    return sum(values) / len(values) if values else None


def summarise(rows: Iterable[Comparison]) -> list[MarkerResult]:
    grouped: dict[tuple[str, str], list[Comparison]] = defaultdict(list)
    for r in rows:
        grouped[r.truth_set, r.marker].append(r)
    known = periods()
    results = []
    for (truth_set, marker), found in grouped.items():
        period = known[marker]
        result = MarkerResult(truth_set, marker, period)
        for r in found:
            result.genotypes += len(r.truth)
            result.deltas.update(r.deltas)
            if not r.deltas:
                result.not_called[r.call.status] += len(r.truth)
        called = [r for r in found if r.deltas]
        result.called_mean = _mean_repeats(called, period)
        missed = [r for r in found if not r.deltas]
        result.not_called_mean = _mean_repeats(missed, period)
        results.append(result)
    return results


def by_support(rows: Sequence[Comparison]) -> list[tuple[str, int, int]]:
    """(supporting reads, matches, compared): how far low-depth calls hold up.

    Each copy counts under its own reads, so a weak second copy doesn't put its
    well-supported partner in a low bin.
    """
    copies = [
        (n, not delta)
        for r in rows
        for delta, n in zip(r.deltas, r.support, strict=True)
    ]
    table = []
    for low, high in SUPPORT_BINS:
        inside = [
            match for n, match in copies if low <= n and (high is None or n <= high)
        ]
        label = f"{low}+" if high is None else str(low) if low == high else ""
        table.append((label or f"{low}-{high}", sum(inside), len(inside)))
    return table


def _delta_text(result: MarkerResult) -> str:
    return " ".join(
        f"{repeats(d, result.period)}:{n}"
        for d, n in sorted(result.deltas.items())
        if d
    )


def _write(path: Path, header: Sequence[str], rows: Iterable[Sequence[object]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f, delimiter="\t", lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)


def _percent(value: float | None) -> str:
    return "–" if value is None else f"{100 * value:.1f}%"


def _headline(rows: Sequence[Comparison]) -> dict[str, Any]:
    compared = sum(len(r.deltas) for r in rows)
    matches = sum(r.matches for r in rows)
    genotypes = sum(len(r.truth) for r in rows)
    return {
        "men": len({r.sample for r in rows}),
        "genotypes": genotypes,
        "compared": compared,
        "matches": matches,
        "agreement": matches / compared if compared else None,
        "call_rate": compared / genotypes if genotypes else None,
    }


def _marker_row(r: MarkerResult) -> tuple[object, ...]:
    low, high = wilson(r.matches, r.compared) if r.compared else (None, None)

    def number(value: float | None, places: int) -> str:
        return "" if value is None else f"{value:.{places}f}"

    return (
        r.truth_set,
        r.marker,
        r.verdict,
        r.genotypes,
        r.compared,
        r.matches,
        number(r.agreement, 4),
        number(low, 4),
        number(high, 4),
        _delta_text(r),
        " ".join(f"{s}:{n}" for s, n in r.not_called.most_common()),
        number(r.called_mean, 2),
        number(r.not_called_mean, 2),
    )


def write_report(
    out: Path,
    rows: Sequence[Comparison],
    skipped: Counter[str],
    failed: Sequence[str],
) -> str:
    """Write every output file and return the Markdown report.

    Per-marker figures leave out the suspect men; ``summary.json`` has the
    headline with and without them.
    """
    lab = [r for r in rows if r.truth_set == "ppy23"]
    odd = suspects(lab)
    kept_lab = [r for r in lab if r.sample not in odd]
    assembly = [r for r in rows if r.truth_set == "assembly"]
    results = summarise([*kept_lab, *assembly])
    support = by_support(kept_lab)
    known = periods()
    columns = "truth_set marker verdict genotypes compared matches agreement"
    columns += " ci_low ci_high deltas not_called called_mean not_called_mean"
    _write(out / "markers.tsv", columns.split(), map(_marker_row, results))
    _write(
        out / "mismatches.tsv",
        "truth_set sample marker truth ours delta support suspect_sample".split(),
        (
            (
                r.truth_set,
                r.sample,
                r.marker,
                "-".join(r.truth),
                "-".join(r.call.alleles or ()),
                ",".join(repeats(d, known[r.marker]) for d in r.deltas),
                ",".join(map(str, r.support)),
                "yes" if r.truth_set == "ppy23" and r.sample in odd else "",
            )
            for r in rows
            if any(r.deltas)
        ),
    )
    by_sample: dict[tuple[str, str], list[Comparison]] = defaultdict(list)
    for r in rows:
        by_sample[r.truth_set, r.sample].append(r)
    heads = {key: _headline(found) for key, found in sorted(by_sample.items())}
    _write(
        out / "samples.tsv",
        ("truth_set", "sample", "genotypes", "compared", "matches"),
        (
            (*key, head["genotypes"], head["compared"], head["matches"])
            for key, head in heads.items()
        ),
    )
    summary = {
        "ppy23_all_men": _headline(lab),
        "ppy23": _headline(kept_lab),
        "suspect_samples": {
            s: {"mismatches": w, "compared": n} for s, (w, n) in odd.items()
        },
        "assembly": {
            man: head for (truth, man), head in heads.items() if truth == "assembly"
        },
        "typing_cells_not_scored": dict(skipped),
        "by_support": [
            {"supporting_reads": s, "matches": m, "compared": n} for s, m, n in support
        ],
        "failed_samples": list(failed),
    }
    (out / "summary.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8"
    )
    text = _markdown(results, summary, assembly)
    (out / "report.md").write_text(text, encoding="utf-8")
    return text


def _markdown(
    results: Sequence[MarkerResult],
    summary: dict[str, Any],
    assembly: Sequence[Comparison],
) -> str:
    head = summary["ppy23"]
    lines = [
        f"PowerPlex Y23: {head['matches']}/{head['compared']} called genotypes agree "
        f"({_percent(head['agreement'])}) in {head['men']} men; "
        f"{_percent(head['call_rate'])} of typed genotypes were called.",
    ]
    if odd := summary["suspect_samples"]:
        names = ", ".join(
            f"{s} ({v['mismatches']} of {v['compared']} differ)" for s, v in odd.items()
        )
        lines.append(f"Left out as probable sample mix-ups: {names}.")
    lines += [
        "",
        "| Marker | Agree | 95% CI | Called | Ours − lab | Mean lab allele, "
        "called / not called | Verdict |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in results:
        if r.truth_set != "ppy23":
            continue
        low, high = wilson(r.matches, r.compared) if r.compared else (None, None)
        means = " / ".join(
            "–" if v is None else f"{v:.1f}" for v in (r.called_mean, r.not_called_mean)
        )
        lines.append(
            f"| {r.marker} | {r.matches}/{r.compared} ({_percent(r.agreement)}) "
            f"| {_percent(low)} to {_percent(high)} "
            f"| {_percent(r.compared / r.genotypes)} "
            f"| {_delta_text(r) or 'none'} | {means} | {r.verdict} |"
        )
    lines += ["", "| Reads supporting the copy | Agree |", "|---|---|"]
    for row in summary["by_support"]:
        m, n = row["matches"], row["compared"]
        if n:
            lines.append(f"| {row['supporting_reads']} | {m}/{n} ({_percent(m / n)}) |")
    known = periods()
    for man, found in summary["assembly"].items():
        wrong = "; ".join(
            f"{r.marker} {'-'.join(r.call.alleles or ())} vs {'-'.join(r.truth)} "
            f"({','.join(repeats(d, known[r.marker]) for d in r.deltas)})"
            for r in assembly
            if r.sample == man and any(r.deltas)
        )
        lines += [
            "",
            f"{man} against the HG002 chrY assembly: {found['matches']}/"
            f"{found['compared']} called copies agree, "
            f"{_percent(found['call_rate'])} called. Differences: {wrong or 'none'}.",
        ]
    return "\n".join(lines) + "\n"


# --- Reads -----------------------------------------------------------------


def alignment_urls(index: Path) -> dict[str, str]:
    """Each 1000 Genomes sample's 30x CRAM on the public S3 mirror."""
    urls = {}
    for line in index.read_text(encoding="utf-8").splitlines():
        cells = line.split("\t")
        if line.startswith("#") or len(cells) < 10:
            continue
        name = cells[0].rsplit("/", 1)[1]
        urls[cells[9]] = f"{S3}/1000G_2504_high_coverage/data/{cells[2]}/{name}"
    return urls


def write_loci(path: Path, panel: str) -> None:
    groups = {m.group for m in select(panel)}
    rows = sorted(
        (max(0, t.start - 1 - PADDING), t.end + PADDING)
        for group, parts in tracts("hg38", True).items()
        for t in parts
        if group in groups
    )
    path.write_text("".join(f"chrY\t{s}\t{e}\n" for s, e in rows), encoding="utf-8")


def _run(command: Sequence[str], cwd: Path) -> None:
    done = subprocess.run(
        command, cwd=cwd, check=False, capture_output=True, text=True, timeout=1800
    )
    if done.returncode:
        raise RuntimeError(f"{command[0]} failed: {done.stderr.strip()[-500:]}")


def fetch_reference(work: Path, download: bool) -> Path:
    path = work / "chrY.fa"
    if not path.exists():
        if not download:
            raise SystemExit(f"{path} is missing; rerun with --download.")
        partial = work / "chrY.part.fa"
        _run(["samtools", "faidx", "-o", str(partial), REFERENCE, "chrY"], work)
        partial.rename(path)
        _run(["samtools", "faidx", str(path)], work)
    return path


def fetch_reads(sample: str, url: str, loci: Path, work: Path, download: bool) -> Path:
    """The reads near ``loci`` as a small indexed BAM."""
    path = work / "reads" / f"{sample}.bam"
    if path.exists() and Path(f"{path}.bai").exists():
        return path
    if not download:
        raise RuntimeError(f"{path} is missing; rerun with --download.")
    # htslib saves the remote index in the working folder.
    scratch = work / "remote-index" / sample
    scratch.mkdir(parents=True, exist_ok=True)
    partial = work / "reads" / f"{sample}.part.bam"
    command = ["samtools", "view", "-b", "-M", "-L", str(loci)]
    if url.endswith(".cram"):
        command += ["-T", str(work / "chrY.fa")]
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        try:
            _run([*command, "-o", str(partial), url], scratch)
            break
        except (RuntimeError, subprocess.TimeoutExpired):
            # Long remote reads drop now and then.
            if attempt == FETCH_ATTEMPTS:
                raise
    partial.rename(path)
    _run(["samtools", "index", str(path)], work)
    for leftover in scratch.iterdir():
        leftover.unlink()
    scratch.rmdir()
    return path


def call_sample(
    sample: str, reads: Path, panel: str, out: Path, min_reads: int
) -> Path:
    outdir = out / "runs" / sample
    command = [sys.executable, "-m", "wgsextract_cli", "lineage", "y-str"]
    command += ["--input", str(reads), "--outdir", str(outdir), "--panel", panel]
    _run([*command, "--min-reads", str(min_reads)], out)
    return outdir / "ystr" / f"{sample}.ystr.tsv"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--work", type=Path, default=Path("tmp/ystr-lab"))
    parser.add_argument("--out", type=Path, default=Path("out/ystr-lab"))
    parser.add_argument(
        "--download", action="store_true", help="Fetch missing public inputs."
    )
    parser.add_argument("--limit", type=int, help="Compare only the first N lab men.")
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--min-reads", type=int, default=2)
    args = parser.parse_args(argv)
    work, out = args.work.resolve(), args.out.resolve()
    (work / "reads").mkdir(parents=True, exist_ok=True)
    out.mkdir(parents=True, exist_ok=True)

    typed, skipped = read_typings(fetch_pinned(*TYPINGS, work, download=args.download))
    urls = alignment_urls(fetch_pinned(*RUN_INDEX, work, download=args.download))
    loci = {truth_set: work / f"{truth_set}.bed" for truth_set in PANELS}
    for truth_set, path in loci.items():
        write_loci(path, PANELS[truth_set])
    fetch_reference(work, args.download)
    lab_men = [sample for sample in typed if sample in urls]
    print(f"{len(lab_men)} of {len(typed)} typed men have 30x reads", flush=True)
    jobs = [("ppy23", s, urls[s], typed[s]) for s in lab_men[: args.limit]]
    assembly = assembly_alleles()
    jobs += [("assembly", s, GIAB.format(s), assembly) for s in ASSEMBLY_MEN]

    def work_on(
        job: tuple[str, str, str, dict[str, Alleles]],
    ) -> list[Comparison] | str:
        truth_set, sample, url, truth = job
        try:
            reads = fetch_reads(sample, url, loci[truth_set], work, args.download)
            table = call_sample(sample, reads, PANELS[truth_set], out, args.min_reads)
        except (RuntimeError, subprocess.TimeoutExpired) as error:
            return f"{sample}: {error}"
        return compare(truth_set, sample, truth, read_calls(table))

    rows: list[Comparison] = []
    failed: list[str] = []
    with ThreadPoolExecutor(args.jobs) as pool:
        for i, result in enumerate(pool.map(work_on, jobs), 1):
            if isinstance(result, str):
                failed.append(result)
                print(result, file=sys.stderr, flush=True)
            else:
                rows += result
            if i % 50 == 0:
                print(f"{i}/{len(jobs)}", flush=True)
    print(write_report(out, rows, skipped, failed))
    if failed:
        print(f"{len(failed)} samples failed", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

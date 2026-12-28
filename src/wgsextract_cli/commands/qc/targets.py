"""Per-target depth of a BED panel and its on- versus off-target enrichment
(``qc coverage --by``), as after Nanopore adaptive sampling.

Two ``samtools depth`` passes with the same read filters as ``--bins``
(default flags, no base or mapping quality minimum, deletions not counted,
both overlapping mates counted): one over the targets fills a depth histogram
per target, and one over the assessed scope sums depth for the off-target mean.
"""

from __future__ import annotations

import logging
import subprocess
import tempfile
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO

from wgsextract_cli.commands.inspect.render import _cram_reference_opts, region_file_tag
from wgsextract_cli.core.alignment.samtools_commands import alignment_index
from wgsextract_cli.core.chromosomes import is_mitochondrial, match_chromosome_name
from wgsextract_cli.core.results import Scalar, current_result, human_output, warn
from wgsextract_cli.core.table_writer import Column, Value, table_path, write_table
from wgsextract_cli.core.temp_directory import scratch_parent
from wgsextract_cli.core.utils import UsageError, WGSExtractError, popen

DEPTHS = (10, 20, 30)


@dataclass
class BedTarget:
    name: str
    chrom: str
    start: int  # 0-based
    end: int
    histogram: dict[int, int] = field(default_factory=dict)

    @property
    def length(self) -> int:
        return self.end - self.start

    def bases_at_least(self, depth: int) -> int:
        return sum(n for d, n in self.histogram.items() if d >= depth)

    @property
    def depth_sum(self) -> int:
        return sum(d * n for d, n in self.histogram.items())

    @property
    def mean(self) -> float:
        return self.depth_sum / self.length

    @property
    def median(self) -> float:
        """The middle depth (the mean of the two middle ones for even lengths)."""
        ranks = {(self.length - 1) // 2, self.length // 2}
        return sum(_nth(self.histogram, r) for r in ranks) / len(ranks)


def _nth(histogram: Mapping[int, int], rank: int) -> int:
    """The depth of the ``rank``-th (0-based) base in depth order."""
    seen = 0
    for depth in sorted(histogram):
        seen += histogram[depth]
        if rank < seen:
            return depth
    raise AssertionError("rank beyond the histogram")


def read_bed(
    path: Path, lengths: Mapping[str, int], *, option: str = "--by"
) -> list[BedTarget]:
    """BED targets in the alignment's contig names (chr1 and 1, chrM and MT
    are matched); unnamed ones are named contig:start-end (1-based)."""
    targets: list[BedTarget] = []
    renamed: dict[str, str] = {}
    unknown: set[str] = set()
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError as exc:
        raise UsageError(f"Cannot read {option} {path}: {exc}") from exc
    for number, line in enumerate(lines, 1):
        if not line.strip() or line.startswith(("#", "track", "browser")):
            continue
        fields = line.split("\t")
        try:
            chrom, start, end = fields[0], int(fields[1]), int(fields[2])
        except (IndexError, ValueError):
            raise UsageError(
                f"{option} {path} line {number} is not BED (contig, start, end): "
                f"{line[:80]!r}"
            ) from None
        if not 0 <= start < end:
            raise UsageError(f"{option} {path} line {number}: start must be below end.")
        contig = match_chromosome_name(chrom, lengths)
        if contig is None:
            unknown.add(chrom)
            continue
        if contig != chrom:
            renamed[chrom] = contig
        if end > lengths[contig]:
            raise UsageError(
                f"{option} {path} line {number}: {chrom}:{end} is beyond the end of "
                f"{contig} ({lengths[contig]:,} bp); is the BED for another build?"
            )
        name = (
            fields[3] if len(fields) > 3 and fields[3] else f"{chrom}:{start + 1}-{end}"
        )
        targets.append(BedTarget(name, contig, start, end))
    if unknown:
        raise UsageError(
            f"{option} {path} names contigs the alignment lacks: {', '.join(sorted(unknown))}."
        )
    if not targets:
        raise UsageError(f"{option} {path} has no targets.")
    for given, contig in sorted(renamed.items()):
        logging.info("%s: %s is %s in the alignment.", option, given, contig)
    return targets


def _merged(
    targets: Sequence[BedTarget], order: Mapping[str, int]
) -> list[tuple[str, int, int]]:
    spans = sorted((order[t.chrom], t.start, t.end, t.chrom) for t in targets)
    merged: list[tuple[str, int, int]] = []
    for _, start, end, chrom in spans:
        if merged and merged[-1][0] == chrom and start <= merged[-1][2]:
            merged[-1] = (chrom, merged[-1][1], max(merged[-1][2], end))
        else:
            merged.append((chrom, start, end))
    return merged


def _segments(
    targets: Sequence[BedTarget],
) -> dict[str, list[tuple[int, int, list[BedTarget]]]]:
    """Per contig, the stretches over which the same targets overlap."""
    by_contig: dict[str, list[BedTarget]] = {}
    for target in targets:
        by_contig.setdefault(target.chrom, []).append(target)
    result: dict[str, list[tuple[int, int, list[BedTarget]]]] = {}
    for chrom, items in by_contig.items():
        items.sort(key=lambda t: t.start)
        cuts = sorted({p for t in items for p in (t.start, t.end)})
        segments = []
        active: list[BedTarget] = []
        following = 0
        for start, end in zip(cuts, cuts[1:], strict=False):
            while following < len(items) and items[following].start <= start:
                active.append(items[following])
                following += 1
            # Every end is a cut, so a target still open here spans the stretch.
            active = [t for t in active if t.end > start]
            if active:
                segments.append((start, end, list(active)))
        result[chrom] = segments
    return result


def _count_depths(
    stream: Iterable[bytes], targets: Sequence[BedTarget]
) -> dict[str, dict[int, int]]:
    """Fill each target's histogram from ``samtools depth`` rows (bases
    samtools leaves out count as depth 0); returns each contig's depth
    histogram over its targets, overlaps counted once."""
    segments = _segments(targets)
    counts: dict[tuple[str, int], dict[bytes, int]] = {}
    current: list[tuple[int, int, list[BedTarget]]] = []
    contig = b""
    index = 0
    histogram: dict[bytes, int] = {}
    for line in stream:
        name, pos, depth = line.split(b"\t")
        if name != contig:
            contig = name
            current = segments.get(name.decode(), [])
            index = 0
            histogram = {}
        position = int(pos) - 1
        while index < len(current) and position >= current[index][1]:
            index += 1
            histogram = {}
        if index == len(current) or position < current[index][0]:
            continue
        if not histogram:
            histogram = counts.setdefault((contig.decode(), index), {})
        histogram[depth] = histogram.get(depth, 0) + 1
    union: dict[str, dict[int, int]] = {c: {} for c in segments}
    for chrom, items in segments.items():
        for index, (start, end, active) in enumerate(items):
            found = {int(d): n for d, n in counts.get((chrom, index), {}).items()}
            found[0] = found.get(0, 0) + (end - start) - sum(found.values())
            for d, n in found.items():
                union[chrom][d] = union[chrom].get(d, 0) + n
            for target in active:
                for d, n in found.items():
                    target.histogram[d] = target.histogram.get(d, 0) + n
    return union


@contextmanager
def _pipeline(commands: Sequence[Sequence[str]], scratch: Path) -> Iterator[IO[bytes]]:
    """The output of ``commands`` piped one into the next; raises if any fails."""
    errors = [tempfile.TemporaryFile(dir=scratch) for _ in commands]
    processes: list[subprocess.Popen[bytes]] = []
    try:
        stdin: IO[bytes] | None = None
        for command, stderr in zip(commands, errors, strict=True):
            process = popen(command, stdin=stdin, stdout=subprocess.PIPE, stderr=stderr)
            processes.append(process)
            if stdin is not None:
                stdin.close()
            stdin = process.stdout
        assert stdin is not None
        with stdin:
            yield stdin
        failed = []
        for command, process, stderr in zip(commands, processes, errors, strict=True):
            if process.wait():
                stderr.seek(0)
                detail = stderr.read().decode(errors="replace").strip()[-2000:]
                failed.append(f"samtools {command[1]} failed: {detail}")
        if failed:
            raise WGSExtractError("\n".join(failed))
    finally:
        for process in processes:
            if process.stdout is not None:
                process.stdout.close()
            if process.poll() is None:
                process.terminate()
                process.wait()
        for stderr in errors:
            stderr.close()


def target_depths(
    input_path: str,
    reference: str | None,
    scratch_bed: Path,
    targets: Sequence[BedTarget],
    lengths: Mapping[str, int],
    *,
    depth_options: Sequence[str] = (),
) -> dict[str, dict[int, int]]:
    """Write the merged intervals to ``scratch_bed`` and fill the target
    histograms. Return each contig's histogram with overlaps counted once.

    With an index only the reads over the targets are decoded (``samtools
    view -M -L``); ``samtools depth -b`` alone reads the whole file.
    """
    merged = _merged(targets, {name: i for i, name in enumerate(lengths)})
    scratch_bed.write_text(
        "".join(f"{c}\t{s}\t{e}\n" for c, s, e in merged),
        encoding="utf-8",
        newline="\n",
    )
    ref = _cram_reference_opts(input_path, reference)
    # -a walks uncovered spans even outside the BED. The histogram fills in
    # absent positions as zeroes without visiting them.
    depth = ["samtools", "depth", "-b", str(scratch_bed), *depth_options]
    index = alignment_index(input_path)
    if index:
        commands = [
            ["samtools", "view", "-u", "-M", "-L", str(scratch_bed), *ref,
             f"{input_path}##idx##{index}"],
            [*depth, "-"],
        ]  # fmt: skip
    else:
        commands = [[*depth, *ref, input_path]]
    with _pipeline(commands, scratch_bed.parent) as stream:
        try:
            return _count_depths(stream, targets)
        except ValueError as exc:
            raise WGSExtractError(f"Unexpected samtools depth row: {exc}") from exc


def _depth_total(
    input_path: str,
    reference: str | None,
    bed: Path,
    contigs: Mapping[str, tuple[int, int]],
) -> int:
    """The depth summed over assessed contig spans, in one pass over the file.

    ``samtools depth`` (not ``bedcov``, whose pileup took over 3 GB on a 60x
    Nanopore genome) prints only covered bases; their third column is summed.
    """
    bed.write_text(
        "".join(f"{c}\t{s}\t{e}\n" for c, (s, e) in contigs.items()),
        encoding="utf-8",
        newline="\n",
    )
    command = [
        "samtools", "depth", "-b", str(bed),
        *_cram_reference_opts(input_path, reference), input_path,
    ]  # fmt: skip
    total = 0
    rest = b""
    with _pipeline([command], bed.parent) as stream:
        while chunk := stream.read(8 << 20):
            data = rest + chunk
            cut = data.rfind(b"\n") + 1
            try:
                total += sum(map(int, data[:cut].split()[2::3]))
            except ValueError as exc:
                raise WGSExtractError(f"Unexpected samtools depth row: {exc}") from exc
            rest = data[cut:]
    if rest.strip():
        raise WGSExtractError(f"Unexpected samtools depth row: {rest[:80]!r}")
    return total


def _columns() -> tuple[Column, ...]:
    return (
        Column("Name", "TEXT", "Target name (BED column 4), else contig:start-end."),
        Column("Contig", "TEXT", "Contig, as the alignment names it."),
        Column("Start", "INTEGER", "Start, 0-based (as in the BED)."),
        Column("End", "INTEGER", "End, exclusive."),
        Column("Length", "INTEGER", "Bases in the target."),
        Column("Mean depth", "REAL", "Mean depth over the target.", ".2f"),
        Column("Median depth", "REAL", "Median depth over the target.", ".1f"),
        *(
            Column(
                f"Fraction >={d}x",
                "REAL",
                f"Fraction of bases at depth {d} or more.",
                ".4f",
            )
            for d in DEPTHS
        ),
        Column(
            "Fraction >=min",
            "REAL",
            "Fraction of bases at --min-depth or more.",
            ".4f",
        ),
        Column("Low", "BOOLEAN", "Mean depth below --min-depth."),
    )


TARGET_TABLE = _columns()
# Targets below --min-depth listed on screen; an exome can have thousands.
_LOW_SHOWN = 50


def _assessed_spans(
    lengths: Mapping[str, int], region: str | None
) -> dict[str, tuple[int, int]]:
    if region is None:
        return {c: (0, n) for c, n in lengths.items()}
    from wgsextract_cli.core.region_selection import literal_region

    try:
        chrom, start, end = literal_region(region, lengths)
    except ValueError as exc:
        raise UsageError(
            f"--region expects a contig or 1-based inclusive interval: {exc}"
        ) from exc
    return {chrom: (start, end)}


def run_target_coverage(
    input_path: str,
    reference: str | None,
    lengths: Mapping[str, int],
    bed_path: Path,
    outdir: str,
    min_depth: int,
    table_format: str = "tsv",
    metadata: Mapping[str, str] | None = None,
    *,
    region: str | None = None,
    recorded_bed: Path | None = None,
) -> Path:
    """Depth per target of ``bed_path``; ``recorded_bed`` is the BED the
    result names as its input when ``bed_path`` is a temporary copy of it."""
    bed_path = bed_path.expanduser()
    outdir = str(Path(outdir).expanduser())
    current_result().add_input(recorded_bed or bed_path, "targets_bed")
    targets = read_bed(bed_path, lengths)
    assessed = _assessed_spans(lengths, region)
    for target in targets:
        span = assessed.get(target.chrom)
        if span is None or not span[0] <= target.start < target.end <= span[1]:
            raise UsageError(
                f"--by target {target.name} ({target.chrom}:{target.start + 1}-"
                f"{target.end}) is outside the assessed scope "
                f"{region or 'whole alignment header'} (--region)."
            )
    order = {name: i for i, name in enumerate(lengths)}
    merged = _merged(targets, order)
    Path(outdir).mkdir(parents=True, exist_ok=True)
    logging.info(
        "Calculating depth over %d targets (%s bases)...",
        len(targets),
        f"{sum(e - s for _, s, e in merged):,}",
    )
    from contextlib import ExitStack

    from wgsextract_cli.core.working_copies import (
        AccessPattern,
        working_alignment,
        working_cram_reference,
    )

    temporary = scratch_parent(outdir)
    needs = [
        (temporary, (len(targets) + len(lengths)) * 1024),
        (outdir, len(targets) * 1024),
    ]
    # Off-target depth streams the file. On-target depth does another full
    # pass only when samtools cannot read the targets through an index.
    nuclear = {c: span for c, span in assessed.items() if not is_mitochondrial(c)}
    off_bases = sum(e - s for s, e in nuclear.values()) - sum(
        e - s for c, s, e in merged if c in nuclear
    )
    indexed = alignment_index(input_path) is not None
    access: AccessPattern = (
        "sampled" if indexed else "multi-pass" if off_bases else "sequential-once"
    )
    scope_fraction = 1.0 if access == "multi-pass" else None
    with (
        ExitStack() as copies,
        tempfile.TemporaryDirectory(dir=temporary, prefix=".by-") as scratch,
    ):
        reads = working_alignment(
            copies,
            input_path,
            access=access,
            scope_fraction=scope_fraction,
            disk=needs,
            indexed=False,
        )
        tool_ref = working_cram_reference(
            copies,
            input_path,
            reference,
            access=access,
            scope_fraction=scope_fraction,
            disk=needs,
        )
        union = Path(scratch, "targets.bed")
        on_depths = target_depths(reads, tool_ref, union, targets, lengths)
        on_sums = {c: sum(d * n for d, n in h.items()) for c, h in on_depths.items()}
        # The mitochondrial contig is left out of off-target: its copy
        # number isn't the nuclear genome's.
        off = 0
        if off_bases:
            logging.info("Summing off-target depth (one pass over the file)...")
            total = _depth_total(reads, tool_ref, Path(scratch, "nuclear.bed"), nuclear)
            off = total - sum(on_sums.get(c, 0) for c in nuclear)

    on = sum(on_sums.values())
    on_bases = sum(e - s for _, s, e in merged)
    on_mean = on / on_bases
    off_mean = off / off_bases if off_bases else 0.0
    enrichment = on_mean / off_mean if off_mean else None
    low = [t for t in targets if t.mean < min_depth]
    # Over the merged targets, so overlapping ones count once.
    covered = sum(n for h in on_depths.values() for d, n in h.items() if d >= min_depth)

    stem = f"{Path(input_path).name}_{bed_path.stem}{region_file_tag(region)}"
    table = Path(table_path(Path(outdir, f"{stem}_target_coverage"), table_format))
    rows: list[tuple[Value, ...]] = [
        (
            t.name, t.chrom, t.start, t.end, t.length, t.mean, t.median,
            *(t.bases_at_least(d) / t.length for d in DEPTHS),
            t.bases_at_least(min_depth) / t.length,
            t.mean < min_depth,
        )
        for t in targets
    ]  # fmt: skip
    write_table(table, TARGET_TABLE, rows, table_format, metadata=metadata)

    summary = [
        f"Assessed scope: {region or 'whole alignment header'}",
        f"Targets: {len(targets)} ({on_bases:,} bases after merging overlaps) "
        f"from {bed_path.name}",
        f"On-target mean depth: {on_mean:.2f}x",
        f"Off-target mean depth: {off_mean:.2f}x over {off_bases:,} bases "
        "(mitochondria left out)",
        "Enrichment (on/off-target mean): "
        + (
            f"{enrichment:.1f}x"
            if enrichment is not None
            else "n/a (no off-target depth)"
        ),
        f"On-target share of the depth counted: {on / (on + off):.2%}"
        if on + off
        else "On-target share of the depth counted: n/a",
        f"Targeted bases at >={min_depth}x: {covered / on_bases:.2%}",
        f"Targets with mean depth below {min_depth}x: {len(low)} of {len(targets)}",
    ]
    summary_path = Path(outdir, f"{stem}_target_summary.txt")
    summary_path.write_text("\n".join(summary) + "\n", encoding="utf-8", newline="\n")

    result = current_result()
    metrics: dict[str, Scalar] = {
        "targets": len(targets),
        "target_bases": on_bases,
        "off_target_bases": off_bases,
        "assessed_scope": region or "whole alignment header",
        "on_target_mean_depth": round(on_mean, 3),
        "off_target_mean_depth": round(off_mean, 3),
        "enrichment": round(enrichment, 2) if enrichment is not None else None,
        "min_depth": min_depth,
        "targets_below_min_depth": len(low),
        "fraction_at_min_depth": round(covered / on_bases, 6),
    }
    result.add_output(table, "target_coverage", metrics={"rows": len(rows)})
    result.add_output(summary_path, "target_summary")
    result.add_metrics(**metrics)
    if low:
        warn(
            "targets_below_min_depth",
            f"{len(low)} of {len(targets)} targets have a mean depth below {min_depth}x.",
            targets=len(low),
            min_depth=min_depth,
        )

    human_output("\n".join(summary))
    if low:
        human_output(f"\nBelow {min_depth}x (mean, median, fraction >={min_depth}x):")
        for t in low[:_LOW_SHOWN]:
            human_output(
                f"  {t.name}\t{t.chrom}:{t.start + 1}-{t.end}\t{t.mean:.1f}x\t"
                f"{t.median:g}x\t{t.bases_at_least(min_depth) / t.length:.1%}"
            )
        if len(low) > _LOW_SHOWN:
            human_output(f"  ... and {len(low) - _LOW_SHOWN:,} more in the table.")
    human_output(f"\nPer-target table: {table}\nSummary: {summary_path}")
    return table

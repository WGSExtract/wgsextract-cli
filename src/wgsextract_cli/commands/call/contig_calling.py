"""Small-variant calling, optionally with contigs sharing the worker budget.

bcftools seeds one random stream per process and draws from it to subsample
every site with more than 255 bases (htslib ``errmod_cal``), so a deep site's
likelihoods depend on every deep site called before it in that process. A
per-contig worker starts that stream afresh, so ``--parallel`` SNP calling
replays the deep stretches of the genome in one process to match one stream:

1. Each worker also lists the columns at least ``_DENSE_DEPTH`` deep, read
   from mpileup's output before ``call -v`` hides the non-variant ones. gVCF
   bands (``mpileup -g``) keep that listing cheap; ``call -v`` skips their
   reference-only records unseen, so they change no call.
2. If more than one contig draws (has a column at least ``_DRAW_DEPTH`` deep),
   one process calls every stretch of dense columns that draws, in alignment
   order, after ``_LEAD_IN`` bases of shallower pileup that reproduce the reads
   mpileup's ``-d`` read cap keeps. No column outside these windows draws, so
   the replay draws the same numbers as one stream.
3. The replay's records replace the workers' inside the windows. Its listing
   of dense columns and its records that do not draw must match the workers';
   if any differ, the contigs that draw are replayed whole instead, which
   matches one stream by construction.

Indel calling never draws for one sample: bcftools computes indel likelihoods
only below 250 reads (``--max-idepth``), and ``call -V snps`` drops the SNP
sites that do draw. Its per-contig workers therefore already match one stream,
once INFO/BQBZ and INFO/MQSBZ are dropped: bcftools never computes them for an
indel and prints the values of the last SNP site with an alternate base, which
at the start of a contig belong to the previous contig. Inputs with several
samples (where both assumptions fail) are called serially.
"""

import bisect
import gzip
import hashlib
import logging
import os
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from itertools import chain, groupby
from pathlib import Path
from threading import Event
from typing import IO

from wgsextract_cli.core import stop
from wgsextract_cli.core._interruptible_pipe import interruptible_pipe
from wgsextract_cli.core.alignment.cram_counts import open_crai
from wgsextract_cli.core.alignment.idxstats import try_idxstats
from wgsextract_cli.core.alignment.memory import available_memory
from wgsextract_cli.core.alignment.metadata import get_bam_header, read_groups
from wgsextract_cli.core.alignment.samtools_commands import alignment_index
from wgsextract_cli.core.execution_context import (
    ContextThreadPoolExecutor,
    context_thread,
    current,
)
from wgsextract_cli.core.process_registry import proc_registry
from wgsextract_cli.core.progress import ContigProgress
from wgsextract_cli.core.ref_library.assets import read_fai_lengths
from wgsextract_cli.core.ref_library.resolver import header_contig_lengths
from wgsextract_cli.core.region_selection import selected_intervals, write_bed_intervals
from wgsextract_cli.core.resource_estimates import bcftools_batches as _batches
from wgsextract_cli.core.resource_estimates import bcftools_workers
from wgsextract_cli.core.stop import completed
from wgsextract_cli.core.temp_directory import move_file, scratch_parent
from wgsextract_cli.core.utils import WGSExtractError, run_command, run_pipeline

from .call_cleanup import indel_cleanup_pipeline

# htslib's errmod_cal shuffles (draws for) a column's bases above 255.
_DRAW_DEPTH = 256
# Below this many bases a column's alive reads stay under mpileup's -d 250
# read cap, even when overlap detection discounts one mate of every pair.
_DENSE_DEPTH = 100
_LEAD_IN = 10_000

Window = tuple[str, int, int]


def _cram_contigs(index: str, names: list[str]) -> set[str]:
    """CRAI reference IDs avoid launching workers for empty CRAM contigs."""
    try:
        with open_crai(index) as source:
            ids = {int(line.split("\t", 1)[0]) for line in source if line.strip()}
        # -2 denotes a multi-reference slice, which may contain any contig.
        if -2 in ids or any(index >= len(names) or index < -2 for index in ids):
            return set(names)
        return {names[index] for index in ids if index >= 0}
    except (OSError, EOFError, ValueError):
        return set(names)


def _bam_contigs(alignment: str, names: list[str]) -> set[str]:
    """Contigs with mapped reads, from the BAM index; all of them if unknown."""
    try:
        rows = try_idxstats(alignment)
    except (WGSExtractError, OSError) as error:
        logging.debug("Calling every contig: idxstats failed: %s", error)
        return set(names)
    if rows is None:
        logging.debug(
            "Calling every contig: idxstats failed or returned malformed output."
        )
        return set(names)
    mapped = {row.name for row in rows if row.mapped != 0}
    return mapped & set(names)


def _parallel_contigs(
    alignment: str, ref: str, threads: str, region: str | None
) -> dict[str, int]:
    # A region may overlap itself or request a different order; keep bcftools'
    # region semantics. Unindexed alignments still support sequential calling.
    if int(threads) <= 1 or region:
        return {}
    contigs = populated_contigs(alignment, ref)
    return contigs if len(contigs) > 1 else {}


def populated_contigs(alignment: str, ref: str) -> dict[str, int]:
    """The alignment's contigs with reads and their lengths, in its (and the
    reference's) order; empty when it has no index or the orders differ."""
    index = alignment_index(alignment)
    if not index:
        return {}
    if not Path(ref + ".fai").is_file():
        from wgsextract_cli.core.fasta_index import build_fasta_indexes

        build_fasta_indexes(ref)
    reference = read_fai_lengths(ref)
    alignment_contigs = list(header_contig_lengths(get_bam_header(alignment)))
    present = set(alignment_contigs)
    contigs = {
        contig: length for contig, length in reference.items() if contig in present
    }
    if list(contigs) != alignment_contigs:
        logging.info(
            "Calling serially to preserve the alignment's contig order "
            "(it differs from the reference index)."
        )
        return {}
    if alignment.lower().endswith(".cram"):
        populated = (
            _cram_contigs(index, alignment_contigs)
            if index.lower().endswith(".crai")
            else set(alignment_contigs)
        )
    else:
        populated = _bam_contigs(alignment, alignment_contigs)
    return {name: length for name, length in contigs.items() if name in populated}


def _pipeline(
    alignment: str,
    ref: str,
    output: str,
    *,
    threads: str,
    region_args: list[str],
    profile: list[str],
    call_args: list[str],
    indels: bool,
    bands: bool = False,
    baq: bool = False,
) -> list[list[str]]:
    mpileup = ["bcftools", "mpileup", *profile]
    if not baq:
        mpileup += ["-B"]
    if not indels:
        mpileup += ["-I"]
    if bands:
        mpileup += ["-g", f"0,{_DENSE_DEPTH},{_DRAW_DEPTH}"]
    # Per-sample read counts (AD is only default from bcftools 1.21) let
    # confidence labels judge allele balance, also once multiallelics are split.
    mpileup += ["-a", "FORMAT/AD,FORMAT/DP", "-C", "50", "-f", ref, "-Ou"]
    mpileup += [*region_args, alignment]
    call = [
        "bcftools", "call", *call_args, "-V", "snps" if indels else "indels",
        "-v", "-m", "--threads", threads,
    ]  # fmt: skip
    if not indels:
        return [mpileup, [*call, "-Oz", "-o", output]]
    return [
        mpileup,
        [*call, "-Ou"],
        *indel_cleanup_pipeline(ref, output, threads),
    ]


def _single_sample(alignment: str) -> bool:
    """Whether mpileup sees at most one sample. Indel calling then never
    subsamples (``--max-idepth`` caps all samples' reads at 250), and gVCF
    bands, which group columns by their shallowest sample, list every deep
    column."""
    samples = set()
    for tags in read_groups(get_bam_header(alignment)):
        if "SM" not in tags:
            return False
        samples.add(tags["SM"])
    return len(samples) <= 1


def _dense_listing(output: str) -> list[str]:
    return [
        "bcftools", "query", "-i", f"MAX(FMT/DP)>={_DENSE_DEPTH}",
        "-f", r"%CHROM\t%POS\t%END\t%REF\t%ALT[\t%DP\t%AD]\n", "-o", output,
    ]  # fmt: skip


@dataclass(frozen=True)
class _Stretch:
    """Dense columns (or bands of them), each within ``2 * _LEAD_IN`` bases of
    the last, that include at least one column that draws."""

    contig: str
    start: int
    end: int  # The last drawing column.
    draws: tuple[tuple[int, int], ...]
    # The listing rows from ``start`` to ``end``, so a replay that keeps
    # different reads, and so different depths or alleles, does not match.
    digest: bytes

    @property
    def window(self) -> Window:
        return (self.contig, max(1, self.start - _LEAD_IN), self.end)


def _read_stretches(path: str) -> list[_Stretch]:
    """Stream a dense listing into its stretches; memory stays proportional to
    the drawing columns, not to every dense column."""
    stretches: list[_Stretch] = []
    contig, start, end = "", 0, 0
    draws: list[tuple[int, int]] = []
    rows = hashlib.sha256()
    digest = b""

    def close() -> None:
        if draws:
            stretches.append(
                _Stretch(contig, start, draws[-1][1], tuple(draws), digest)
            )

    with open(path, encoding="utf-8") as listing:
        for line in listing:
            fields = line.split("\t")
            row_start, row_end = int(fields[1]), int(fields[2])
            if fields[0] != contig or row_start - end > 2 * _LEAD_IN:
                close()
                contig, start, draws, rows = fields[0], row_start, [], hashlib.sha256()
            end = row_end
            rows.update(line.encode())
            if (
                max(int(dp) if dp.isdigit() else 0 for dp in fields[5::2])
                >= _DRAW_DEPTH
            ):
                draws.append((row_start, row_end))
                digest = rows.digest()
    close()
    return stretches


@dataclass
class _PumpCancellation:
    shared: Event | None
    local: Event = field(default_factory=Event)

    def is_set(self) -> bool:
        return self.local.is_set() or bool(self.shared and self.shared.is_set())


def _pump(
    source: list[str],
    sinks: Sequence[list[list[str]]],
    copy: Callable[[IO[bytes], list[IO[bytes]]], None],
    *,
    description: str,
    cancel_event: Event | None,
    env: Mapping[str, str] | None = None,
) -> None:
    """Run ``source`` and let ``copy`` feed its output to each sink pipeline."""
    descriptors: set[int] = set()
    outputs: list[IO[bytes]] = []
    threads = []
    errors: list[BaseException] = []
    cancelled = _PumpCancellation(cancel_event)
    scope = current().process_scope

    def cancel() -> None:
        cancelled.local.set()
        if cancel_event is not None:
            cancel_event.set()
        if scope is not None and stop.on_main_thread():
            proc_registry.cleanup(scope)

    def allocate_pipe() -> tuple[int, int]:
        pair = os.pipe()
        descriptors.update(pair)
        return pair

    def pipe(fd: int, mode: str) -> IO[bytes]:
        stream = open(fd, mode)  # noqa: SIM115 -- ownership transferred below
        descriptors.remove(fd)
        try:
            if not stop.checkpoints_enabled():
                return stream
            wrapped = interruptible_pipe(stream, cancel)
            assert wrapped is not None
            return wrapped
        except BaseException:
            stream.close()
            raise

    def run(stages: list[list[str]], stdin: int | None, stdout: int | None) -> None:
        own = stdout if stdin is None else stdin
        assert own is not None
        try:
            run_pipeline(
                stages,
                stdin=stdin,
                stdout=stdout,
                env=env,
                description=description,
                cancel_event=cancelled,
            )
        except BaseException as error:
            errors.append(error)
            cancelled.local.set()
        finally:
            # Our copy of the child's end: closing it lets the reader see EOF,
            # or the writer see a broken pipe, once the child has gone.
            os.close(own)

    failure: BaseException | None = None
    failed_before_cleanup = False
    setup_complete = False
    try:
        source_read, source_write = allocate_pipe()
        pipes = [allocate_pipe() for _ in sinks]
        workers = [([source], None, source_write)] + [
            (stages, read, None) for stages, (read, _) in zip(sinks, pipes, strict=True)
        ]
        for stages, stdin, stdout in workers:
            thread = context_thread(
                target=run, args=(stages, stdin, stdout), daemon=True
            )
            thread.start()
            threads.append(thread)
            own = stdout if stdin is None else stdin
            assert own is not None
            descriptors.remove(own)
        for _, write in pipes:
            outputs.append(pipe(write, "wb"))
        with pipe(source_read, "rb") as stream:
            setup_complete = True
            copy(stream, outputs)
    except BaseException as error:
        failed_before_cleanup = True
        failure = error
        if isinstance(error, KeyboardInterrupt):
            cancel()
        else:
            # Workers record their failure before closing their pipe end. Keep
            # that cause rather than a resulting I/O error or incomplete record.
            if setup_complete and errors:
                failure = errors[0]
            cancelled.local.set()
    finally:
        for fd in descriptors:
            os.close(fd)
        for output in outputs:
            try:
                output.close()
            except KeyboardInterrupt as error:
                cancel()
                failure = error
            except OSError as error:
                failure = failure or error
        try:
            for thread in threads:
                if isinstance(failure, KeyboardInterrupt):
                    thread.join(timeout=2)
                    continue
                while thread.is_alive():
                    stop.checkpoint()
                    thread.join(timeout=0.1)
        except KeyboardInterrupt:
            cancel()
            for thread in threads:
                thread.join(timeout=2)
            raise
    if failure is not None and (
        failed_before_cleanup or isinstance(failure, KeyboardInterrupt)
    ):
        raise failure
    # A sink that exits early breaks the pipe; its own error says why.
    if errors:
        raise errors[0]
    if failure:
        raise failure


def _tee(source: IO[bytes], outputs: list[IO[bytes]]) -> None:
    while chunk := source.read(1 << 20):
        for output in outputs:
            output.write(chunk)


def _pos(record: bytes) -> int:
    return int(record.split(b"\t", 2)[1])


def _split_by_contig(calls: str, work: Path) -> dict[str, Path]:
    """Stream the replay's records into one file per contig, so splicing never
    holds a whole contig's calls in memory."""
    files: dict[str, Path] = {}
    with gzip.open(calls, "rb") as replay:
        records = (line for line in replay if not line.startswith(b"#"))
        for name, lines in groupby(records, lambda line: line.split(b"\t", 1)[0]):
            contig = name.decode()
            path = files.setdefault(contig, work / f"replay{len(files):06d}.gz")
            # A contig the regions revisit appends a gzip member.
            with gzip.open(path, "ab", compresslevel=1) as output:
                output.writelines(lines)
    Path(calls).unlink()
    return files


class _Splice:
    """Copy a worker's records, replacing those inside ``windows`` with the
    replay's, and note whether the records at columns that do not draw agree."""

    def __init__(
        self,
        windows: list[Window],
        replay: Path | None,
        draws: list[tuple[int, int]],
        verify: bool,
    ) -> None:
        self.windows = [(start, end) for _, start, end in windows]
        self.replay = replay
        self.draws = draws
        self.verify = verify
        self.agrees = True
        self.replayed: list[bytes] = []

    @staticmethod
    def _within(spans: list[tuple[int, int]], pos: int) -> bool:
        index = bisect.bisect_right(spans, pos, key=lambda span: span[0]) - 1
        return index >= 0 and pos <= spans[index][1]

    def _undrawn(self, lines: list[bytes]) -> list[bytes]:
        return [line for line in lines if not self._within(self.draws, _pos(line))]

    def _records(self) -> Iterator[bytes]:
        """The replay's records, read lazily: a whole contig's may not fit."""
        if self.replay is None:
            return
        with gzip.open(self.replay, "rb") as records:
            for line in records:
                if self.verify:
                    self.replayed.append(line)
                yield line

    def __call__(self, source: IO[bytes], outputs: list[IO[bytes]]) -> None:
        (output,) = outputs
        replay = self._records()
        pending = next(replay, None)
        replaced = []
        for line in source:
            if line.startswith(b"#"):
                output.write(line)
                continue
            pos = _pos(line)
            if self._within(self.windows, pos):
                if self.verify:
                    replaced.append(line)
                continue
            while pending is not None and _pos(pending) < pos:
                output.write(pending)
                pending = next(replay, None)
            output.write(line)
        while pending is not None:
            output.write(pending)
            pending = next(replay, None)
        if self.verify:
            self.agrees = self._undrawn(replaced) == self._undrawn(self.replayed)


@dataclass
class _ContigCaller:
    alignment: str
    ref: str
    profile: list[str]
    call_args: list[str]
    indels: bool
    baq: bool = False
    bands: bool = False
    workers: int = 1
    cancelled: Event | None = None
    # Added to the calling bcftools' environment (mimalloc on Apple Silicon).
    environment: Mapping[str, str] = field(default_factory=dict)

    @property
    def description(self) -> str:
        return "InDel variant calling" if self.indels else "SNP variant calling"

    def call(
        self,
        output: str,
        region_args: list[str],
        label: str | None,
        threads: str,
        listing: str | None = None,
    ) -> None:
        """Call into ``output``, also listing dense columns into ``listing``."""
        stages = _pipeline(
            self.alignment,
            self.ref,
            output,
            threads=threads,
            region_args=region_args,
            profile=self.profile,
            call_args=self.call_args,
            indels=self.indels,
            bands=self.bands,
            baq=self.baq,
        )
        description = self.description + (f" ({label})" if label else "")
        env = {**os.environ, **self.environment} if self.environment else None
        if listing is None:
            run_pipeline(
                stages, env=env, description=description, cancel_event=self.cancelled
            )
        else:
            _pump(
                stages[0], [stages[1:], [_dense_listing(listing)]], _tee,
                description=description, cancel_event=self.cancelled, env=env,
            )  # fmt: skip

    def run_all(self, tasks: Sequence[Callable[[], None]]) -> None:
        with ContextThreadPoolExecutor(max_workers=self.workers) as pool:
            futures = [pool.submit(task) for task in tasks]
            try:
                for future in completed(futures):
                    future.result()
            except BaseException:
                if self.cancelled:
                    self.cancelled.set()
                for future in futures:
                    future.cancel()
                raise

    def match_one_stream(
        self,
        batches: list[dict[str, int]],
        parts: list[str],
        listings: list[str],
        work: str,
    ) -> list[str]:
        """``parts``, with the columns that draw called as one stream would."""
        stretches = [item for listing in listings for item in _read_stretches(listing)]
        drawing = list(dict.fromkeys(item.contig for item in stretches))
        # A worker's stream is one stream's until a second contig draws.
        if len(drawing) < 2:
            return parts
        contigs = {name: length for batch in batches for name, length in batch.items()}
        drawing_set = set(drawing)
        names, parts = _split_drawing_batches(
            batches, parts, Path(work, "split"), drawing_set
        )
        spliced = self._replay(names, parts, stretches, Path(work, "windows"))
        if spliced is None:
            logging.warning(
                "Deep-site replay windows disagreed with the per-contig calls; "
                f"replaying the {len(drawing)} contigs with deep sites whole."
            )
            spliced = self._replay(
                names, parts, stretches, Path(work, "contigs"),
                whole={name: contigs[name] for name in drawing},
            )  # fmt: skip
        assert spliced is not None
        return spliced

    def _replay(
        self,
        names: list[str],
        parts: list[str],
        stretches: list[_Stretch],
        work: Path,
        *,
        whole: dict[str, int] | None = None,
    ) -> list[str] | None:
        """Call the stretches' windows (or ``whole`` contigs, unverified) in one
        process and splice them into ``parts``, or None if the replay's dense
        columns or a record that does not draw differ from the workers'."""
        verify = whole is None
        windows = (
            [item.window for item in stretches]
            if whole is None
            else [(name, 1, length) for name, length in whole.items()]
        )
        work.mkdir()
        request = work / "regions.tsv"
        request.write_text(
            "".join(f"{contig}\t{start}\t{end}\n" for contig, start, end in windows),
            encoding="utf-8", newline="\n",
        )  # fmt: skip
        bases = sum(end - start + 1 for _, start, end in windows)
        logging.info(
            f"Calling {len(windows)} deep stretches ({bases:,} bp) in one process "
            "so their subsampling matches a single stream."
        )
        calls, listing = str(work / "calls.vcf.gz"), str(work / "dense.tsv")
        self.call(calls, ["-R", str(request)], "deep sites", "0", listing)
        if verify and _read_stretches(listing) != stretches:
            return None
        records = _split_by_contig(calls, work)
        by_contig: dict[str, list[Window]] = {}
        for window in windows:
            by_contig.setdefault(window[0], []).append(window)
        spliced = list(parts)
        splices: dict[int, _Splice] = {}
        for index, name in enumerate(names):
            if name in by_contig:
                splices[index] = _Splice(
                    by_contig[name],
                    records.get(name),
                    [
                        span
                        for item in stretches
                        if item.contig == name
                        for span in item.draws
                    ],
                    verify,
                )
                spliced[index] = str(work / f"{index:06d}.bcf")

        def splice(index: int) -> None:
            _pump(
                ["bcftools", "view", "--no-version", parts[index]],
                [[["bcftools", "view", "--no-version", "-Ou", "-o", spliced[index]]]],
                splices[index],
                description=f"Splicing deep-site calls ({names[index]})",
                cancel_event=self.cancelled,
            )

        self.run_all([partial(splice, index) for index in splices])
        if not all(item.agrees for item in splices.values()):
            return None
        return spliced


def _split_drawing_batches(
    batches: list[dict[str, int]],
    parts: list[str],
    work: Path,
    drawing: set[str],
) -> tuple[list[str], list[str]]:
    """Split only batches containing at least one drawing contig so untouched
    multi-contig batches stay combined for ``bcftools concat``."""
    names: list[str] = []
    out_parts: list[str] = []
    to_split_batches: list[dict[str, int]] = []
    to_split_parts: list[str] = []
    slots: list[tuple[bool, int]] = []
    for batch, part in zip(batches, parts, strict=True):
        if len(batch) > 1 and any(name in drawing for name in batch):
            slots.append((True, len(to_split_batches)))
            to_split_batches.append(batch)
            to_split_parts.append(part)
        else:
            slots.append((False, len(out_parts)))
            names.append(next(iter(batch)) if len(batch) == 1 else "")
            out_parts.append(part)
    if not to_split_batches:
        return names, out_parts
    split_parts = _split_batches(to_split_batches, to_split_parts, work)
    final_names: list[str] = []
    final_parts: list[str] = []
    split_cursor = 0
    for is_split, idx in slots:
        if is_split:
            batch = to_split_batches[idx]
            for contig_name in batch:
                final_names.append(contig_name)
                final_parts.append(split_parts[split_cursor])
                split_cursor += 1
        else:
            final_names.append(names[idx])
            final_parts.append(out_parts[idx])
    return final_names, final_parts


def _split_batches(
    batches: list[dict[str, int]], parts: list[str], work: Path
) -> list[str]:
    """Stream one compressed part per contig, so deep-site calls can be spliced
    contig by contig without loading a whole batch into memory."""
    work.mkdir()
    split: list[str] = []
    for batch, part in zip(batches, parts, strict=True):
        if len(batch) == 1:
            split.append(part)
            continue
        paths = {
            name: work / f"{len(split) + offset:06d}.vcf.gz"
            for offset, name in enumerate(batch)
        }
        written: set[str] = set()
        header: list[bytes] = []
        with gzip.open(part, "rb") as source:
            first_record: bytes | None = None
            for line in source:
                if line.startswith(b"#"):
                    header.append(line)
                else:
                    first_record = line
                    break
            header_bytes = b"".join(header)
            if first_record is not None:
                records = chain((first_record,), source)
                for chrom_bytes, lines in groupby(
                    records, lambda line: line.split(b"\t", 1)[0]
                ):
                    contig = chrom_bytes.decode()
                    target = paths[contig]
                    if contig not in written:
                        with gzip.open(target, "wb", compresslevel=1) as out:
                            out.write(header_bytes)
                            out.writelines(lines)
                        written.add(contig)
                    else:
                        with gzip.open(target, "ab", compresslevel=1) as out:
                            out.writelines(lines)
        for name in batch:
            target = paths[name]
            if name not in written:
                with gzip.open(target, "wb", compresslevel=1) as out:
                    out.write(header_bytes)
            split.append(str(target))
    return split


def _then_report(
    task: Callable[[], None], progress: ContigProgress, contigs: Sequence[str]
) -> None:
    task()
    for contig in contigs:
        progress.done(contig)


def calling_contigs(
    alignment: str, ref: str, threads: str, region: str | None, parallel: bool
) -> dict[str, int]:
    """Contigs to call in separate workers; empty to call in one stream."""
    contigs = _parallel_contigs(alignment, ref, threads, region) if parallel else {}
    if contigs and not _single_sample(alignment):
        logging.info(
            "Calling serially: with several samples, bcftools subsamples deep "
            "SNP and indel sites in ways per-contig workers cannot reproduce."
        )
        return {}
    return contigs


def calling_jobs(
    contigs: dict[str, int], threads: str
) -> tuple[list[dict[str, int]], int]:
    """The jobs `call_small_variants` groups ``contigs`` into, and how many
    workers run them (0 when it calls in one stream)."""
    if not contigs:
        return [], 0
    workers = min(int(threads), len(contigs))
    batches = _batches(contigs, workers)
    return batches, min(workers, len(batches))


def fitting_workers(contigs: Mapping[str, int], workers: int) -> int:
    """``workers``, or as many of them as the RAM available now holds. The calls
    don't depend on the number of workers, only the time they take."""
    if workers <= 1:
        return workers
    try:
        available = available_memory()
    except (OSError, ValueError):
        return workers
    fitting = bcftools_workers(contigs, workers, available)
    if fitting < workers:
        logging.warning(
            "Calling %d contig(s) at a time instead of %d to fit the %.1f GiB of RAM "
            "available. The calls are the same but take longer; closing other "
            "programs first lets more run at once.",
            fitting,
            workers,
            available / 1024**3,
        )
    return fitting


def mpileup_region_args(region: str | None, ref: str, work: str) -> list[str]:
    if not region:
        return []
    if "{" not in region:
        return ["-r", region]
    # Unlike bcftools view, mpileup reparses contig names containing colons.
    # A regions file carries those names as a separate field.
    path = Path(work, "selected.bed")
    intervals = selected_intervals(
        region, read_fai_lengths(ref), commas=True, files=False
    )
    write_bed_intervals(path, intervals)
    return ["-R", str(path)]


def call_small_variants(
    alignment: str,
    ref: str,
    output: str,
    *,
    threads: str,
    region: str | None,
    profile: list[str],
    call_args: list[str],
    contigs: dict[str, int],
    workers: int | None = None,
    indels: bool = False,
    baq: bool = False,
    environment: Mapping[str, str] | None = None,
    tool_ref: str | None = None,
) -> None:
    """Call into ``output``: per-contig workers for ``contigs`` (from
    `calling_contigs`), or one bcftools stream when it is empty. ``workers``
    runs fewer of them at once than ``threads``.
    ``environment`` is added to the calling bcftools processes' environment.
    Plan regions from ``ref``; only bcftools reads ``tool_ref`` when supplied."""
    caller = _ContigCaller(
        alignment,
        tool_ref or ref,
        profile,
        call_args,
        indels,
        baq=baq,
        environment=dict(environment or {}),
    )
    if not contigs:
        if region and "{" in region:
            with tempfile.TemporaryDirectory(
                dir=scratch_parent(Path(output).parent), prefix=".wgse_call_"
            ) as work:
                caller.call(
                    output, mpileup_region_args(region, ref, work), region, threads
                )
        else:
            caller.call(output, ["-r", region] if region else [], region, threads)
        return

    replays = caller.bands = not indels
    batches, caller.workers = calling_jobs(contigs, str(workers or threads))
    caller.cancelled = Event()
    logging.info(
        f"Calling {len(contigs)} contigs in {len(batches)} jobs "
        f"with {caller.workers} workers."
    )
    with tempfile.TemporaryDirectory(
        dir=scratch_parent(Path(output).parent), prefix=".wgse_call_"
    ) as work:
        parts, listings, tasks = [], [], []
        progress = ContigProgress(contigs, contigs)
        for index, batch in enumerate(batches):
            # A TSV keeps names such as HLA-A*01:01:01:01 literal; -r would
            # interpret the colon as a coordinate separator.
            request = Path(work, f"{index:06d}.regions.tsv")
            request.write_text(
                "".join(f"{name}\t1\t{length}\n" for name, length in batch.items()),
                encoding="utf-8",
                newline="\n",
            )
            contig = next(iter(batch))
            if len(batch) > 1:
                contig += f" and {len(batch) - 1} more contigs"
            parts.append(str(Path(work, f"{index:06d}.vcf.gz")))
            listings.append(str(Path(work, f"{index:06d}.dense.tsv")))
            call = partial(
                caller.call,
                parts[-1],
                ["-R", str(request)],
                contig,
                "0",
                listings[-1] if replays else None,
            )  # fmt: skip
            tasks.append(partial(_then_report, call, progress, list(batch)))
        # Longest jobs first, so a large contig late in the .fai (chrX) doesn't
        # run alone at the end; parts keep their .fai order below.
        order = sorted(range(len(batches)), key=lambda i: -sum(batches[i].values()))
        caller.run_all([tasks[i] for i in order])
        if replays:
            parts = caller.match_one_stream(batches, parts, listings, work)
        # A file list avoids Windows' command-line length limit for references
        # with thousands of scaffolds. Parts stay in .fai order, not finish order.
        file_list = Path(work, "parts.txt")
        file_list.write_text(
            "".join(f"{part}\n" for part in parts), encoding="utf-8", newline="\n"
        )
        merged = str(Path(work, "merged.vcf.gz"))
        concat = ["bcftools", "concat", "--threads", threads, "-f", str(file_list)]
        if caller.bands:
            # mpileup -g adds these definitions, but call -v keeps no blocks.
            run_pipeline(
                [
                    [*concat, "-Ou"],
                    [
                        "bcftools",
                        "annotate",
                        "--no-version",
                        "-x",
                        "INFO/END,INFO/MIN_DP",
                        "--threads",
                        threads,
                        "-Oz",
                        "-o",
                        merged,
                        "-",
                    ],
                ],  # fmt: skip
                description="SNP gather",
                stderr_dir=work,
                fail_fast=True,
            )
        else:
            run_command([*concat, "-Oz", "-o", merged])
        move_file(merged, output)
        for suffix in (".tbi", ".csi"):
            Path(output + suffix).unlink(missing_ok=True)

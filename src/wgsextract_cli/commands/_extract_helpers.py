import contextlib
import logging
import math
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator, Sequence
from os import devnull, fspath
from pathlib import Path
from typing import IO, Literal, NamedTuple

from wgsextract_cli.core.alignment.cram_header import read_cram_header
from wgsextract_cli.core.alignment.fastq import (
    discarded_read_count,
    warn_discarded_reads,
)
from wgsextract_cli.core.alignment.metadata import (
    bam_header_with_sequences,
    get_bam_header,
)
from wgsextract_cli.core.alignment.publication import guard_alignment_output
from wgsextract_cli.core.alignment.samtools_commands import parse_memory
from wgsextract_cli.core.artifact_facts import read_header
from wgsextract_cli.core.atomic_output import atomic_outputs_enabled
from wgsextract_cli.core.messages import LOG_MESSAGES
from wgsextract_cli.core.paths import PathInput, absolute_path
from wgsextract_cli.core.ref_library.assets import (
    ReferenceProbe,
    input_stem,
    read_fai_lengths,
)
from wgsextract_cli.core.ref_library.bounded import (
    reference_length_clash,
    select_y_mt_reference,
    unconfirmed_message,
)
from wgsextract_cli.core.ref_library.models import sequence_lengths
from wgsextract_cli.core.ref_library.resolver import verify_reference_fasta
from wgsextract_cli.core.region_selection import (
    is_region_file,
    normalized_regions,
    region_items,
)
from wgsextract_cli.core.remote_input import is_url
from wgsextract_cli.core.resource_policy import (
    samtools_thread_args,
    split_pipeline_threads,
)
from wgsextract_cli.core.run_log import is_run_log_path
from wgsextract_cli.core.temp_directory import configured_temp_directory
from wgsextract_cli.core.utils import (
    UsageError,
    WGSExtractError,
    get_resource_defaults,
    get_resource_threads,
    run_command,
    run_pipeline,
)
from wgsextract_cli.core.variant_files import (
    calculate_bam_md5,
    resolve_reference,
    verify_paths_exist,
)

# islice() takes one more than the entry bound.
_Y_MT_EXECUTION_PROBE = ReferenceProbe(
    max_index_bytes=None, max_entries=sys.maxsize - 1
)


class BaseArgs(NamedTuple):
    threads: str
    memory: str | None
    outdir: str
    cram_opt: list[str]
    ref: str | None


def base_args(
    input_path: PathInput | None,
    *,
    ref: PathInput | None,
    outdir: PathInput | None,
    threads: int | str | None,
    memory: str | None,
    region: str | None = None,
    stage: Literal["sort", "compression"] = "compression",
    budget_memory: bool = True,
    y_mt_reference: bool = False,
) -> BaseArgs:
    """Validate the input, create the output directory and resolve the reference."""
    if not input_path:
        raise UsageError(LOG_MESSAGES["input_required"])
    input_path = fspath(input_path)
    verify_paths_exist({"--input": input_path})
    logging.debug(f"Input file: {str(absolute_path(input_path))}")

    if budget_memory:
        threads, memory = get_resource_defaults(threads, memory, stage=stage)
    else:
        threads, memory = get_resource_threads(threads, stage=stage), None
    outdir = fspath(outdir) if outdir else str(absolute_path(input_path).parent)
    Path(outdir).mkdir(parents=True, exist_ok=True)
    logging.debug(f"Output directory: {str(absolute_path(outdir))}")

    ref_arg = os.path.expanduser(fspath(ref)) if ref else None
    if y_mt_reference:
        resolved_ref = _resolve_y_mt_reference(input_path, ref_arg)
        cram_opt = ["-T", resolved_ref] if resolved_ref else []
        return BaseArgs(threads, memory, outdir, cram_opt, resolved_ref)

    try:
        header = get_bam_header(input_path) or ""
        resolved_ref = resolve_reference(
            ref_arg,
            calculate_bam_md5(input_path, header=header),
            header=header,
        )
    except (OSError, RuntimeError, ValueError) as e:
        raise WGSExtractError(f"Failed to resolve the reference: {e}") from e
    if resolved_ref and Path(resolved_ref).is_dir():
        logging.warning(
            f"No reference matching {input_path} was found in {resolved_ref}; "
            "continuing without one."
        )
        resolved_ref = None
    logging.debug(f"Resolved reference: {resolved_ref}")
    if resolved_ref:
        verify_paths_exist({"--ref": resolved_ref})

    contigs = _alignment_contigs(input_path)
    if contigs:
        resolved_ref = _matching_reference(input_path, ref_arg, resolved_ref, contigs)
        _check_region(region, contigs, input_path)

    cram_opt = ["-T", resolved_ref] if resolved_ref else []
    return BaseArgs(threads, memory, outdir, cram_opt, resolved_ref)


def _resolve_y_mt_reference(input_path: str, ref_arg: str | None) -> str | None:
    cram = input_path.lower().endswith(".cram")
    path = Path(input_path)
    header = (
        read_cram_header(path) or get_bam_header(input_path)
        if cram
        else bam_header_with_sequences(path, read_header(path, "bam"))
    )
    try:
        selection = select_y_mt_reference(
            ref_arg,
            header or "",
            probe=_Y_MT_EXECUTION_PROBE,
            use_online_approvals=True,
            warn_build_mismatch=True,
        )
        reference = selection.reference
        if reference.unconfirmed is not None:
            raise WGSExtractError(
                f"{unconfirmed_message(reference.unconfirmed)}. "
                "Pass --ref <FASTA> with readable indexes."
            )
        if reference.fasta is not None:
            verify_reference_fasta(reference.fasta)
    except (OSError, RuntimeError, ValueError) as e:
        raise WGSExtractError(f"Failed to resolve the reference: {e}") from e

    fasta = reference.fasta
    if fasta is None:
        if ref_arg and Path(ref_arg).is_dir():
            logging.warning(
                f"No reference matching {input_path} was found in {ref_arg}; "
                "continuing without one."
            )
        elif ref_arg:
            verify_paths_exist({"--ref": ref_arg})
        return None
    verify_paths_exist({"--ref": fasta})
    if selection.clash is not None:
        _reject_reference_clash(
            selection.clash.detail(fasta, input_path), explicit=selection.explicit
        )
        return None
    return str(fasta)


def _alignment_contigs(path: str) -> dict[str, int]:
    """A BAM/CRAM's @SQ lengths (empty for other inputs or an unreadable one)."""
    if not str(path).lower().endswith((".bam", ".cram")):
        return {}
    try:
        header = run_command(["samtools", "view", "-H", path], capture_output=True)
    except (OSError, subprocess.SubprocessError):
        return {}
    return sequence_lengths(header.stdout)


def _matching_reference(
    input_path: str, ref_arg: str | None, ref: str | None, contigs: dict[str, int]
) -> str | None:
    """The reference, unless its contigs contradict the alignment's: CRAM
    encoded against the wrong genome only fails when it's decoded."""
    lengths = read_fai_lengths(ref) if ref else {}
    clash = reference_length_clash(contigs, lengths)
    if not ref or not clash:
        return ref
    _reject_reference_clash(
        clash.detail(ref, input_path),
        explicit=bool(ref_arg and Path(ref_arg).is_file()),
    )
    return None


def _reject_reference_clash(detail: str, *, explicit: bool) -> None:
    if explicit:
        raise WGSExtractError(detail)
    logging.warning(f"{detail} Continuing without a reference; pass --ref.")


def _check_region(region: str | None, contigs: dict[str, int], path: str) -> None:
    """samtools writes an empty file for a region naming no contig of the input."""
    if not region or is_region_file(region):  # a BED file of regions
        return
    try:
        normalized_regions(region, contigs)
    except ValueError as exc:
        raise WGSExtractError(f"Invalid region for {path}: {exc}") from exc


def samtools_region_args(region: str | None) -> tuple[list[str], list[str]]:
    """Split an already-normalized selection into view options and operands."""
    if not region:
        return [], []
    if is_region_file(region):
        return ["-M", "-L", region], []
    regions = region_items(region, commas=True, files=False)
    return (["-M"] if len(regions) > 1 else []), regions


def derive_output_path(input_path: PathInput, outdir: PathInput, suffix: str) -> str:
    """Return <outdir>/<input stem><suffix>, refusing to overwrite the input."""
    out_path = Path(outdir) / (input_stem(input_path) + suffix)
    guard_alignment_output(out_path, input_path)
    return str(out_path)


def named_output_path(path: str, outdir: str) -> str:
    """A bare file name goes in --outdir; a path with a directory is used as given."""
    named = Path(path)
    if named.name == path:
        return str(Path(outdir, path))
    if named.drive and not named.root:
        # Windows D:name is relative to drive D's working folder, not outdir.
        raise UsageError(
            f"{path}: name the file alone (it goes in --outdir) or by its full path."
        )
    return path


@contextlib.contextmanager
def cleanup_files(
    temp: Sequence[PathInput] = (),
    on_failure: Sequence[PathInput] = (),
    *,
    preserve_outputs: bool = False,
) -> Iterator[None]:
    """Always delete ``temp`` files; delete ``on_failure`` (partial outputs) only
    if the block raises, so they are never mistaken for complete results.
    Only staged writers may opt into preserving previous final outputs."""
    succeeded = False
    try:
        yield
        succeeded = True
    finally:
        failed = [] if succeeded or preserve_outputs else on_failure
        for path in [*temp, *failed]:
            if is_run_log_path(Path(path)):
                continue
            with contextlib.suppress(FileNotFoundError):
                Path(path).unlink()


def region_or_gene(
    region: str | None,
    gene: str | None,
    input_path: PathInput,
    resolved_ref: str | None,
) -> str | None:
    """Return ``region``, or ``gene`` resolved to coordinates; None if neither is set."""
    if region:
        return str(region)
    if not gene:
        return None

    from wgsextract_cli.core.config import settings
    from wgsextract_cli.core.gene_map import (
        gene_coords,
        gene_map_build,
        resolve_gene_map_reflib,
    )
    from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary

    detected = ReferenceLibrary(
        resolved_ref, skip_full_search=True, input_path=fspath(input_path)
    ).build
    build = gene_map_build(detected)

    configured_reflib = settings.get("reference_library")
    reflib_dir = resolve_gene_map_reflib(
        resolved_ref,
        str(configured_reflib) if configured_reflib else None,
        build,
    )
    if not reflib_dir:
        raise WGSExtractError(
            "Reference library not found. Please provide a --ref or set "
            "reference_library in config.toml."
        )

    resolved_region = gene_coords(reflib_dir, gene, build)
    logging.info(f"Resolved gene {gene} to {resolved_region}")
    return str(resolved_region)


_COLLATE_HEADROOM = 64 * 1024**2
# Streaming estimates when no read count or record sample is available: the
# worst tiny record-allocation projections (13.42x BAM / 64.83x CRAM) plus 50%,
# rounded up. These are heuristics, not enforced RSS bounds.
_STREAM_BAM_EXPANSION = 30
_STREAM_CRAM_EXPANSION = 100
# samtools collate keeps one bam1_t slot per record of the largest bucket. A
# slot's data buffer only grows, to a power of two, as buckets reuse it; this is
# its fixed bam1_t, sort-element and allocator overhead (measured, see
# resource_estimates.md).
_COLLATE_RECORD_OVERHEAD = 128


def _collate_buckets(input_path: PathInput, threads: str, memory: str) -> int:
    """Temp files for `samtools collate`, which holds one in memory at a time.

    70x CRAM / 20x BAM file size against the sort memory budget (threads x
    per-thread memory). Collate's output order depends on this count, so
    streamed and file extraction use the same one and give identical pairs to
    the aligner. At most 200 files stay under macOS's default limit of 256
    open files.
    """
    try:
        size = Path(input_path).stat().st_size
    except OSError:
        size = 0
    expansion = 70 if Path(input_path).suffix.lower() == ".cram" else 20
    amount, unit = parse_memory(memory)
    budget = int(int(threads) * amount * (1024**3 if unit == "G" else 1024**2))
    return min(200, max(64, math.ceil(size * expansion / budget)))


def collate_working_memory(
    input_path: PathInput,
    threads: str,
    memory: str,
    *,
    records: int | None = None,
    max_record_bytes: int | None = None,
) -> int:
    """Estimated resident memory of `samtools collate` holding its largest bucket.

    ``threads`` sizes the sort-memory budget, not the codec worker count.
    With the input's record count and the largest sampled BAM record, each
    held record costs that record's power-of-two buffer plus fixed overhead;
    the largest bucket allows six standard deviations over the mean for mates
    that share a name hash. Otherwise falls back to calibrated 30x BAM / 100x
    CRAM file-size expansions.
    """
    buckets = _collate_buckets(input_path, threads, memory)
    if records and max_record_bytes:
        mean = records / buckets
        held = math.ceil(mean + 6 * math.sqrt(2 * mean))
        slot = 1 << (max_record_bytes - 1).bit_length()
        return held * (slot + _COLLATE_RECORD_OVERHEAD) + _COLLATE_HEADROOM
    try:
        size = Path(input_path).stat().st_size
    except OSError:
        size = 0
    expansion = (
        _STREAM_CRAM_EXPANSION
        if Path(input_path).suffix.lower() == ".cram"
        else _STREAM_BAM_EXPANSION
    )
    return math.ceil(size * expansion / buckets) + _COLLATE_HEADROOM


def _fastq_stages(
    input_path: PathInput,
    out_r1: PathInput,
    out_r2: PathInput,
    *,
    threads: str,
    memory: str,
    temporary: str,
    singletons: PathInput,
    cram_opt: list[str] | None = None,
    region: str | None = None,
    out_other: PathInput | None = None,
    from_stdin: bool = False,
    memory_threads: str | None = None,
) -> list[Sequence[str | Path]]:
    interleaved_stdout = fspath(out_r1) == "-" and fspath(out_r2) == "-"
    if interleaved_stdout:
        view_t, collate_t, fastq_t = split_pipeline_threads(
            threads, (2, 1, 1), caps=(None, 1, 1)
        )
    else:
        view_t, collate_t, fastq_t = split_pipeline_threads(
            threads, (2, 1, 3), caps=(None, 2, None)
        )
    view: list[str | Path] = [
        "samtools",
        "view",
        "-uh",
        "--no-PG",
        *samtools_thread_args(view_t),
    ]
    if cram_opt:
        view.extend(
            Path(arg) if i and cram_opt[i - 1] in ("-T", "--reference") else arg
            for i, arg in enumerate(cram_opt)
        )
    source = fspath(input_path) if is_url(input_path) else Path(input_path)
    region_options, regions = samtools_region_args(region)
    view.extend([*region_options, "--", "-" if from_stdin else source, *regions])
    collate = [
        "samtools",
        "collate",
        "-u",
        "-O",
        "--no-PG",
        *samtools_thread_args(collate_t),
    ]
    collate += [
        "-n",
        str(_collate_buckets(input_path, memory_threads or threads, memory)),
        "-T",
        str(Path(temporary, "collate")),
        "-",
    ]
    fastq = ["samtools", "fastq", "-1", fspath(out_r1), "-2", fspath(out_r2)]
    fastq += ["-s", fspath(singletons)]
    if out_other:
        fastq += ["-0", fspath(out_other)]
    fastq += ["-n", *samtools_thread_args(fastq_t), "-"]
    return [view, collate, fastq]


def _collate_progress(
    source: IO[bytes], temporary: str
) -> Callable[[], tuple[float, float]]:
    """The shares of the input read and of the pairs written. samtools reads
    ``source`` as its stdin, sharing its offset; collate spools the input into
    bucket files, then writes them out one at a time, deleting each."""
    size = os.fstat(source.fileno()).st_size or 1
    peak = 0

    def spooled() -> int:
        total = 0
        for entry in os.scandir(temporary):
            if entry.name.startswith("collate"):
                with contextlib.suppress(FileNotFoundError):
                    total += entry.stat().st_size
        return total

    def estimate() -> tuple[float, float]:
        nonlocal peak
        read = os.lseek(source.fileno(), 0, os.SEEK_CUR) / size
        left = spooled()
        peak = max(peak, left)
        return read, 1 - left / peak if read >= 1 and peak else 0.0

    return estimate


class PairedFastqStream(NamedTuple):
    stages: list[Sequence[str | Path]]
    discarded_fastq: Path


@contextlib.contextmanager
def paired_fastq_stream(
    input_path: PathInput,
    *,
    threads: str,
    memory: str,
    temp_parent: PathInput,
    cram_opt: list[str] | None = None,
    memory_threads: str | None = None,
) -> Iterator[PairedFastqStream]:
    """Interleaved pairs and scratch for discarded reads, owned by this context."""
    with tempfile.TemporaryDirectory(
        dir=configured_temp_directory() or temp_parent, prefix=".collate_"
    ) as tmp:
        other = Path(tmp, "other.fastq.gz")
        yield PairedFastqStream(
            _fastq_stages(
                input_path,
                "-",
                "-",
                threads=threads,
                memory=memory,
                memory_threads=memory_threads,
                temporary=tmp,
                singletons=devnull,
                out_other=other,
                cram_opt=cram_opt,
            ),
            other,
        )


def alignments_to_fastq(
    input_path: PathInput,
    out_r1: PathInput,
    out_r2: PathInput,
    *,
    threads: str,
    memory: str,
    temp_parent: PathInput,
    cram_opt: list[str] | None = None,
    region: str | None = None,
    out_other: PathInput | None = None,
    out_singletons: PathInput | None = None,
    heartbeat: bool = False,
    expected_reads: int | None = None,
    memory_threads: str | None = None,
) -> None:
    """
    Pair up a BAM/CRAM's reads and write FASTQs (samtools view | collate | fastq).

    Standard collate groups mates in pseudo-random order, as a name sort does,
    but faster. Its fast mode (-f) would keep reads in genomic order, which skews
    aligners that estimate insert sizes per batch. Temp files go under
    ``temp_parent`` (the output directory) because a whole genome needs far more
    space than the system temp dir usually has. Singletons are discarded unless
    ``out_singletons`` is given; READ_OTHER reads go to ``out_other`` if given,
    else are discarded with a warning. ``memory_threads`` sizes the bucket
    budget independently of the codec worker count.
    """
    with (
        cleanup_files(
            on_failure=[
                out_r1,
                out_r2,
                *([out_other] if out_other else []),
                *([out_singletons] if out_singletons else []),
            ],
            preserve_outputs=atomic_outputs_enabled(),
        ),
        tempfile.TemporaryDirectory(
            dir=configured_temp_directory() or temp_parent, prefix=".collate_"
        ) as tmp,
        contextlib.ExitStack() as outputs,
    ):
        from wgsextract_cli.core.atomic_output import safe_output

        staged_r1 = outputs.enter_context(safe_output(out_r1))
        staged_r2 = outputs.enter_context(safe_output(out_r2))
        staged_other = (
            outputs.enter_context(safe_output(out_other)) if out_other else None
        )
        staged_singletons = (
            outputs.enter_context(safe_output(out_singletons))
            if out_singletons
            else None
        )
        # samtools fastq reports its count only at the end, so the heartbeat
        # follows collate's progress (see _collate_progress).
        source = (
            outputs.enter_context(open(input_path, "rb"))
            if region is None and Path(input_path).is_file()
            else None
        )
        run_pipeline(
            _fastq_stages(
                input_path,
                staged_r1,
                staged_r2,
                threads=threads,
                memory=memory,
                memory_threads=memory_threads,
                temporary=tmp,
                singletons=staged_singletons or Path(tmp, "singletons.fastq"),
                cram_opt=cram_opt,
                region=region,
                out_other=staged_other or Path(tmp, "other.fastq.gz"),
                from_stdin=source is not None,
            ),
            stdin=source,
            stdout=subprocess.DEVNULL,
            estimate=_collate_progress(source, tmp) if source else None,
            description="FASTQ extraction",
            heartbeat=heartbeat,
            expected_reads=expected_reads,
        )
        if not staged_other:
            warn_discarded_reads(discarded_read_count(Path(tmp, "other.fastq.gz")))

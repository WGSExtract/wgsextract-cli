"""Offline quality-only rewrites, with bounded preflight and guarded publication."""

from __future__ import annotations

import hashlib
import io
import logging
import subprocess
import tempfile
import zlib
from array import array
from collections.abc import Generator, Iterator
from contextlib import ExitStack, contextmanager
from importlib import import_module
from pathlib import Path
from types import ModuleType
from typing import IO, cast

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._runtime import checkpoint
from wgsextract_cli.api._specs.reads.bin_quality import ReadsBinQualityParams
from wgsextract_cli.commands._repair_common import _tail
from wgsextract_cli.commands.reads.fastq import (
    _stage_outputs,
    _validate_manifest,
    _validate_sources,
)
from wgsextract_cli.core.alignment.publication import refuse_output_aliases
from wgsextract_cli.core.alignment.samtools_commands import alignment_index_candidates
from wgsextract_cli.core.bgzf import bgzip_command
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.dependency_checks import verify_dependencies
from wgsextract_cli.core.fastq_archive import (
    batches,
    line_content,
    open_fastq,
)
from wgsextract_cli.core.fastq_reads import fastq_stem, is_fastq_path
from wgsextract_cli.core.output_location import (
    default_output_directory,
    single_output_path,
)
from wgsextract_cli.core.process_registry import wait_with_cancel
from wgsextract_cli.core.quality_binning import (
    BIN_QUALITY_PG_ID,
    QualitySample,
    bin_qualities,
    bins_spec,
    has_bin_quality_program,
    resolve_bins,
    sample_quality,
    translate_table,
)
from wgsextract_cli.core.ref_library.assets import input_stem
from wgsextract_cli.core.resource_policy import (
    configured_compression_threads,
    samtools_thread_args,
    split_pipeline_threads,
)
from wgsextract_cli.core.results import current_result
from wgsextract_cli.core.utils import WGSExtractError, popen


def _fastq_records(
    sources: tuple[Path, ...],
    table: bytes,
    threads: int = 1,
    *,
    bgzip: bool = False,
    sample: bool = True,
) -> Generator[tuple[int, bytes, bytes, bytes, bytes]]:
    with ExitStack() as stack:
        readers = tuple(
            stack.enter_context(
                _fastq_reader(path, threads, bgzip=bgzip, sample=sample)
            )
            for path in sources
        )
        for batch in batches(readers, 1 << 20):
            checkpoint()
            for index, records in enumerate(batch):
                for header, seq, plus, qual in records:
                    sequence, quality = line_content(seq), line_content(qual)
                    binned = bin_qualities(sequence, quality, table)
                    ending = qual[len(quality) :]
                    yield (
                        index,
                        sequence,
                        quality,
                        header + seq + plus + qual if sample else b"",
                        header + seq + plus + binned + ending,
                    )


@contextmanager
def _fastq_reader(
    path: Path, threads: int, *, bgzip: bool, sample: bool
) -> Iterator[IO[bytes]]:
    with path.open("rb") as source:
        compressed = source.read(2) == b"\x1f\x8b"
    if bgzip and compressed:
        with _pipe_reader(
            bgzip_command("-dc", str(path), threads=threads), sample=sample
        ) as reader:
            yield reader
    else:
        with open_fastq(path) as reader:
            yield cast(IO[bytes], reader)


@contextmanager
def _sam_reader(
    source: Path, ref: Path | None, threads: int, *, sample: bool = False
) -> Iterator[IO[bytes]]:
    with _pipe_reader(
        [
            "samtools",
            "view",
            "--no-PG",
            "-h",
            *samtools_thread_args(threads),
            *(["-T", str(ref), "--input-fmt-option", "decode_md=0"] if ref else []),
            str(source),
        ],
        sample=sample,
    ) as reader:
        yield reader


@contextmanager
def _pipe_reader(command: list[str], *, sample: bool) -> Iterator[IO[bytes]]:
    with tempfile.TemporaryFile() as error:
        process = popen(
            command,
            stdout=subprocess.PIPE,
            stderr=error,
        )
        assert process.stdout is not None
        try:
            yield process.stdout
            stopped = sample and process.poll() is None
            if stopped:
                process.terminate()
            process.stdout.close()
            try:
                code = process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _kill_process(process)
                killed_code = process.poll()
                if killed_code is None:
                    raise WGSExtractError(
                        f"{command[0]} reader did not exit after being killed."
                    ) from None
                code = killed_code
            if code and not stopped:
                raise WGSExtractError(
                    f"{command[0]} reader failed (exit {code}): {_tail(error)}"
                )
        finally:
            process.stdout.close()
            if process.poll() is None:
                _kill_process(process)


def _kill_process(process: subprocess.Popen[bytes]) -> None:
    """Bound exception/cancellation cleanup without masking the original error."""
    process.kill()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        logging.warning("Process %s did not exit after being killed.", process.pid)


@contextmanager
def _bgzf_writer(
    staged: IO[bytes], threads: int, *, bgzip: bool
) -> Iterator[IO[bytes]]:
    if not bgzip:
        try:
            import pysam
        except ImportError as exc:
            raise WGSExtractError(
                "BGZF output needs bgzip on PATH or the optional pysam package. "
                "Install bgzip (available on Windows, macOS and Linux), or pysam "
                "on macOS/Linux, then retry."
            ) from exc
        with pysam.BGZFile(str(staged.name), "wb", index=None) as writer:
            yield cast(IO[bytes], writer)
        return
    with tempfile.TemporaryFile() as error:
        process = popen(
            bgzip_command("-c", threads=threads),
            stdin=subprocess.PIPE,
            stdout=staged,
            stderr=error,
        )
        assert process.stdin is not None
        try:
            with process.stdin:
                yield process.stdin
            if not wait_with_cancel(process):
                raise WGSExtractError(
                    f"bgzip writer failed (exit {process.returncode}): {_tail(error)}"
                )
        except BrokenPipeError as exc:
            raise WGSExtractError(f"bgzip writer failed: {_tail(error)}") from exc
        finally:
            if process.poll() is None:
                _kill_process(process)


class _FloatAuxTags(WGSExtractError):
    """The rewrite must restart without a SAM-text round trip."""


def _binary_codec() -> ModuleType:
    try:
        return import_module("pysam")
    except ImportError as exc:
        raise WGSExtractError(
            "Float auxiliary tags need the optional pysam package to preserve precision. "
            "Use a macOS/Linux installation with pysam; native Windows and minimal "
            "installs without pysam cannot rewrite these inputs. No output written."
        ) from exc


def _sam_records(
    stream: IO[bytes], table: bytes, *, allow_float: bool = False
) -> Iterator[tuple[bytes, bytes, bytes, bytes]]:
    for count, line in enumerate(stream, 1):
        if not count % 10_000:
            checkpoint()
        if line.startswith(b"@"):
            yield b"", b"", line, line
            continue
        fields = line.rstrip(b"\n").split(b"\t")
        if len(fields) < 11:
            raise WGSExtractError("Invalid SAM record from samtools.")
        if not allow_float and any(
            field[3:5] == b"f:" or field[3:7] == b"B:f," for field in fields[11:]
        ):
            raise _FloatAuxTags(
                "Input contains float auxiliary tags (f or B:f); samtools SAM text loses precision. No output written."
            )
        quality = fields[10]
        if quality != b"*":
            fields[10] = bin_qualities(fields[9], quality, table)
        # SAM uses '*' for both a single Q9 and missing QUAL. This also
        # covers custom bins that would create Q9, not just input qualities.
        if len(fields[9]) == 1 and fields[9] != b"*" and fields[10] == b"*":
            raise WGSExtractError(
                "Ambiguous single-base QUAL '*': SAM cannot distinguish Q9 from "
                "missing quality. This input or mapping cannot be rewritten "
                "without risking quality loss. No output written."
            )
        yield (
            fields[9],
            quality if quality != b"*" else b"",
            line,
            b"\t".join(fields) + b"\n",
        )


def _alignment_sample_records(
    reader: IO[bytes], table: bytes, *, allow_float: bool = False
) -> Iterator[tuple[bytes, bytes, bytes, bytes]]:
    for record in _sam_records(reader, table, allow_float=allow_float):
        if record[2].startswith(b"@"):
            if has_bin_quality_program(record[2].decode("utf-8", errors="replace")):
                raise WGSExtractError(
                    "Input is already binned (@PG records reads bin-quality). No output written."
                )
        else:
            yield record


def _rewrite_alignment(
    source: Path,
    staged: IO[bytes],
    ref: Path | None,
    version: str | None,
    table: bytes,
    scheme: str,
    read_threads: int,
    write_threads: int,
    mapping: str | None = None,
) -> None:
    options = (
        [
            "-C",
            "-T",
            str(ref),
            "--output-fmt-option",
            f"version={version}",
            "--output-fmt-option",
            "store_md=1",
            "--output-fmt-option",
            "store_nm=1",
        ]
        if version
        else ["-b"]
    )
    with (
        _sam_reader(source, ref, read_threads) as reader,
        tempfile.TemporaryFile() as error,
    ):
        writer = popen(
            [
                "samtools",
                "view",
                "--no-PG",
                *options,
                *samtools_thread_args(write_threads),
                "-",
            ],
            stdin=subprocess.PIPE,
            stdout=staged,
            stderr=error,
        )
        assert writer.stdin is not None
        restart = False
        try:
            pg_ids: set[bytes] = set()
            inserted = False
            with writer.stdin:
                for _, _, before, after in _sam_records(reader, table):
                    if before.startswith(b"@PG\t"):
                        pg_ids.update(
                            field[3:]
                            for field in before.rstrip().split(b"\t")
                            if field.startswith(b"ID:")
                        )
                    if not before.startswith(b"@") and not inserted:
                        _write_pg(writer.stdin, pg_ids, scheme, mapping)
                        inserted = True
                    writer.stdin.write(after)
                if not inserted:
                    _write_pg(writer.stdin, pg_ids, scheme, mapping)
            if not wait_with_cancel(writer):
                raise WGSExtractError(
                    f"samtools writer failed (exit {writer.returncode}): {_tail(error)}"
                )
        except _FloatAuxTags:
            restart = True
            raise
        except BrokenPipeError as exc:
            raise WGSExtractError(f"samtools writer failed: {_tail(error)}") from exc
        finally:
            if writer.poll() is None:
                _kill_process(writer)
            if restart and writer.poll() is None:
                # The binary rewrite truncates the same staged file. A live
                # writer could still append stale bytes after that truncation.
                raise WGSExtractError(
                    "samtools writer did not exit after being killed. "
                    "Cannot restart quality binning while it is still running. "
                    "No output written."
                )


def _rewrite_alignment_binary(
    source: Path,
    staged: IO[bytes],
    ref: Path | None,
    version: str | None,
    table: bytes,
    scheme: str,
    read_threads: int,
    write_threads: int,
    mapping: str | None = None,
) -> None:
    pysam = _binary_codec()
    # A late float tag may have left a partial SAM-path output. Start again.
    staged.seek(0)
    staged.truncate()
    numeric_table = bytes(table[q + 33] - 33 if q <= 93 else q for q in range(256))
    try:
        reader = pysam.AlignmentFile(
            str(source),
            reference_filename=str(ref) if ref else None,
            threads=read_threads,
            format_options=[b"decode_md=0"] if version else [],
            check_sq=False,
        )
    except (OSError, ValueError) as exc:
        raise WGSExtractError(
            f"Cannot open BAM/CRAM input for quality binning: {source}. "
            "Check that the file is readable and valid and, for CRAM, that "
            "--ref matches its reference. No output written."
        ) from exc
    with reader:
        # pysam appends a blank line to SQ-less headers; it cannot precede @PG.
        header = str(reader.header).rstrip("\n")
        if header:
            header += "\n"
        pg = io.BytesIO()
        ids = {entry["ID"].encode() for entry in reader.header.to_dict().get("PG", [])}
        _write_pg(pg, ids, scheme, mapping)
        header += pg.getvalue().decode()
        with pysam.AlignmentFile(
            staged,
            "wc" if version else "wb",
            header=pysam.AlignmentHeader.from_text(header),
            reference_filename=str(ref) if ref else None,
            threads=write_threads,
            format_options=(
                [f"version={version}".encode(), b"store_md=1", b"store_nm=1"]
                if version
                else []
            ),
        ) as writer:
            for count, record in enumerate(reader.fetch(until_eof=True)):
                if not count % 10_000:
                    checkpoint()
                quality = record.query_qualities
                sequence = (record.query_sequence or "").encode()
                rewritten = (
                    bin_qualities(sequence, bytes(quality), numeric_table)
                    if quality is not None
                    else None
                )
                # Keep the SAM path's fail-closed single-base contract even
                # when a float elsewhere selects this binary implementation.
                if len(sequence) == 1 and (
                    quality is None or quality[0] == 9 or rewritten == b"\x09"
                ):
                    raise WGSExtractError(
                        "Ambiguous single-base QUAL '*': Q9 or missing quality. "
                        "This input or mapping cannot be rewritten. No output written."
                    )
                if rewritten is not None:
                    # The setter replaces only BAM's QUAL region, not the aux bytes.
                    record.query_qualities = array("B", rewritten)
                writer.write(record)


def _write_pg(
    stream: IO[bytes], ids: set[bytes], scheme: str, mapping: str | None
) -> None:
    identifier = BIN_QUALITY_PG_ID.encode()
    suffix = 1
    while identifier in ids:
        identifier = f"{BIN_QUALITY_PG_ID}.{suffix}".encode()
        suffix += 1
    resolved = mapping or bins_spec(resolve_bins(scheme, None)[1])
    command = (
        ("reads bin-quality --bins " + resolved)
        if scheme == "custom"
        else ("reads bin-quality --scheme " + scheme)
    )
    stream.write(
        b"@PG\tID:"
        + identifier
        + b"\tPN:wgsextract\tDS:quality-bins="
        + resolved.encode()
        + b"\tCL:"
        + command.encode()
        + b"\n"
    )


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1 << 20):
            checkpoint()
            digest.update(chunk)
    return digest.hexdigest()


def run_bin_quality(params: ReadsBinQualityParams) -> None:
    scheme, ranges = resolve_bins(params.scheme, params.bins)
    mapping = bins_spec(ranges)
    sources = tuple(
        path.expanduser().absolute()
        for path in (params.input, params.input_r2)
        if path is not None
    )
    _validate_sources(sources)
    source_states = [p.stat() for p in sources]
    fastq = is_fastq_path(sources[0])
    if not fastq and sources[0].suffix.lower() not in (".bam", ".cram"):
        raise WGSExtractError("Input must be BAM, CRAM or FASTQ.")
    if (len(sources) == 2 and (not fastq or not is_fastq_path(sources[1]))) or (
        params.output_r2 and len(sources) != 2
    ):
        raise WGSExtractError("Mate input/output options apply only to paired FASTQ.")
    ref = params.ref.expanduser().absolute() if params.ref else None
    version = None
    if sources[0].suffix.lower() == ".cram":
        if not ref or not ref.is_file():
            raise WGSExtractError(
                "CRAM binning needs a local reference FASTA; pass --ref."
            )
        with sources[0].open("rb") as source:
            header = source.read(6)
        if header[:4] != b"CRAM" or len(header) != 6:
            raise WGSExtractError("Invalid CRAM file header.")
        version = f"{header[4]}.{header[5]}"
    folder = params.outdir or default_output_directory(sources)
    outputs = tuple(
        Path(
            single_output_path(
                source,
                explicit,
                folder,
                f"{fastq_stem(source) if fastq else input_stem(source)}_{scheme}{'.fastq.gz' if fastq else source.suffix.lower()}",
            )
        )
        for source, explicit in zip(
            sources, (params.output, params.output_r2), strict=False
        )
    )
    protected = (*sources, *((ref,) if ref else ()))
    refuse_output_aliases(outputs, protected, input_indexes=not fastq)
    _validate_manifest(protected, outputs)
    for output in outputs:
        if output.exists() or output.is_symlink():
            raise WGSExtractError(
                f"Output already exists: {output}; choose a new output."
            )
        if not fastq:
            for index_path in alignment_index_candidates(output):
                if index_path.exists() or index_path.is_symlink():
                    raise WGSExtractError(
                        f"Output index already exists: {index_path}; choose a new output. "
                        "Existing indexes will not be changed."
                    )
    table = translate_table(ranges)
    read_threads, _, write_threads = split_pipeline_threads(
        configured_compression_threads(params.threads), (1, 1, 2), caps=(None, 1, None)
    )
    bgzip = fastq and get_tool_path("bgzip") is not None
    # Each mate has its own codec process; share the stage's budget between them.
    read_threads = max(1, read_threads // len(sources))
    write_threads = max(1, write_threads // len(sources))
    binary = False
    try:
        if fastq:
            samples = []
            for source_path in sources:
                records = _fastq_records(
                    (source_path,), table, read_threads, bgzip=bgzip
                )
                try:
                    mate_sample = sample_quality(
                        (seq, qual, before, after)
                        for _, seq, qual, before, after in records
                    )
                finally:
                    records.close()
                if (
                    mate_sample.bases >= 10_000
                    and min(mate_sample.levels) + 33 >= 64
                    and 75 < max(mate_sample.levels) + 33 <= 104
                ):
                    raise WGSExtractError(
                        f"FASTQ sample for {source_path} has quality bytes consistent "
                        "with Phred+64 input (minimum >=64, 75 < maximum <=104). "
                        "Input must be Phred+33. No output written."
                    )
                samples.append(mate_sample)
            bases = sum(item.bases for item in samples)
            sample = QualitySample(
                tuple(sorted({level for item in samples for level in item.levels})),
                sum(item.records for item in samples),
                bases,
                sum(item.saving_percent * item.bases for item in samples) / bases
                if bases
                else 0.0,
            )
        else:
            verify_dependencies(["samtools"])
            try:
                with _sam_reader(sources[0], ref, read_threads, sample=True) as reader:
                    sample = sample_quality(_alignment_sample_records(reader, table))
            except _FloatAuxTags:
                _binary_codec()
                binary = True
                # SAM text is safe for this estimate, never for writing tags.
                with _sam_reader(sources[0], ref, read_threads, sample=True) as reader:
                    sample = sample_quality(
                        _alignment_sample_records(reader, table, allow_float=True)
                    )
    except (OSError, EOFError, zlib.error, ValueError) as exc:
        raise WGSExtractError(f"Quality binning failed: {exc}") from exc
    logging.info(
        "Sample: %d records, %d distinct quality levels (%s); estimated compressed saving %.1f%% (sample zlib estimate, not a BAM/CRAM prediction).",
        sample.records,
        len(sample.levels),
        ", ".join(map(str, sample.levels)),
        sample.saving_percent,
    )
    result = current_result()
    result.add_metrics(
        scheme=scheme,
        sampled_records=sample.records,
        quality_levels=len(sample.levels),
        estimated_saving_percent=sample.saving_percent,
    )
    if not sample.records:
        raise WGSExtractError("Input contains no reads.")
    if not sample.bases:
        raise WGSExtractError(
            "Input contains no quality values to bin. No output written."
        )
    if len(sample.levels) <= 8:
        if sample.bases >= 10_000:
            raise WGSExtractError(
                f"Input is already binned ({len(sample.levels)} sampled quality levels, eight or fewer); binning would save little. No output written."
            )
        logging.warning(
            "Sample has eight or fewer quality levels but fewer than 10,000 bases; too small to identify already-binned input. Continuing."
        )
    inputs = [
        {"path": str(path), "sha256": _digest(path), "size_bytes": path.stat().st_size}
        for path in sources
    ]
    try:
        with _stage_outputs(outputs, protected, move=True) as staged:
            if fastq:
                with ExitStack() as stack:
                    writers = [
                        stack.enter_context(
                            _bgzf_writer(
                                cast(IO[bytes], output), write_threads, bgzip=bgzip
                            )
                        )
                        for output in staged
                    ]
                    for index, _, _, _, after in _fastq_records(
                        sources, table, read_threads, bgzip=bgzip, sample=False
                    ):
                        writers[index].write(after)
            else:
                arguments = (
                    sources[0],
                    cast(IO[bytes], staged[0]),
                    ref,
                    version,
                    table,
                    scheme,
                    read_threads,
                    write_threads,
                    mapping,
                )
                if binary:
                    _rewrite_alignment_binary(*arguments)
                else:
                    try:
                        _rewrite_alignment(*arguments)
                    except _FloatAuxTags:
                        _rewrite_alignment_binary(*arguments)
            for path, before in zip(sources, source_states, strict=True):
                after_stat = path.stat()
                if any(
                    getattr(before, name) != getattr(after_stat, name)
                    for name in (
                        "st_dev",
                        "st_ino",
                        "st_size",
                        "st_mtime_ns",
                        "st_ctime_ns",
                    )
                ):
                    raise WGSExtractError(
                        f"Input changed during quality binning: {path}"
                    )
    except (OSError, EOFError, zlib.error, ValueError) as exc:
        raise WGSExtractError(f"Quality binning failed: {exc}") from exc
    before_size = sum(path.stat().st_size for path in sources)
    after_size = sum(path.stat().st_size for path in outputs)
    result.set_details(
        {
            "scheme": scheme,
            "bins": mapping,
            "inputs": inputs,
            "sample_quality_levels": list(sample.levels),
            "cram_version": version,
        }
    )
    result.add_metrics(
        size_before_bytes=before_size,
        size_after_bytes=after_size,
        saving_percent=100 * (1 - after_size / before_size),
    )
    for index, output in enumerate(outputs, 1):
        result.add_input(sources[index - 1], f"reads_r{index}")
        result.add_output(output, f"binned_reads_r{index}", no_overwrite=True)
        logging.info("Saved %s", output)
    logging.info(
        "Size before: %d bytes; after: %d bytes (%.1f%% saving).",
        before_size,
        after_size,
        100 * (1 - after_size / before_size),
    )


cmd_bin_quality = cli_handler(ReadsBinQualityParams, run_bin_quality)

"""Offline quality-only rewrites, with bounded preflight and guarded publication."""

from __future__ import annotations

import hashlib
import logging
import subprocess
import tempfile
from collections.abc import Generator, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import IO, cast

import pysam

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
from wgsextract_cli.core.dependency_checks import verify_dependencies
from wgsextract_cli.core.fastq_archive import (
    FastqArchiveError,
    batches,
    line_content,
    open_fastq,
)
from wgsextract_cli.core.fastq_reads import is_fastq_path
from wgsextract_cli.core.output_location import (
    default_output_directory,
    single_output_path,
)
from wgsextract_cli.core.quality_binning import (
    bin_qualities,
    bins_spec,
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
    sources: tuple[Path, ...], table: bytes
) -> Generator[tuple[int, bytes, bytes, bytes, bytes]]:
    with ExitStack() as stack:
        readers = tuple(stack.enter_context(open_fastq(path)) for path in sources)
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
                        header + seq + plus + qual,
                        header + seq + plus + binned + ending,
                    )


@contextmanager
def _sam_reader(
    source: Path, ref: Path | None, threads: int, *, sample: bool = False
) -> Iterator[IO[bytes]]:
    with tempfile.TemporaryFile() as error:
        process = popen(
            [
                "samtools",
                "view",
                "--no-PG",
                "-h",
                *samtools_thread_args(threads),
                *(["-T", str(ref), "--input-fmt-option", "decode_md=0"] if ref else []),
                str(source),
            ],
            stdout=subprocess.PIPE,
            stderr=error,
        )
        assert process.stdout is not None
        try:
            yield process.stdout
            if sample and process.poll() is None:
                process.terminate()
            code = process.wait()
            if code and not (sample and code in (-15, -13)):
                raise WGSExtractError(
                    f"samtools reader failed (exit {code}): {_tail(error)}"
                )
        finally:
            process.stdout.close()
            if process.poll() is None:
                process.kill()
                process.wait()


def _sam_records(
    stream: IO[bytes], table: bytes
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
        quality = fields[10]
        if quality != b"*":
            fields[10] = bin_qualities(fields[9], quality, table)
        yield (
            fields[9],
            quality if quality != b"*" else b"",
            line,
            b"\t".join(fields) + b"\n",
        )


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
            code = writer.wait()
            if code:
                raise WGSExtractError(
                    f"samtools writer failed (exit {code}): {_tail(error)}"
                )
        except BrokenPipeError as exc:
            writer.wait()
            raise WGSExtractError(f"samtools writer failed: {_tail(error)}") from exc
        finally:
            if writer.poll() is None:
                writer.kill()
                writer.wait()


def _write_pg(
    stream: IO[bytes], ids: set[bytes], scheme: str, mapping: str | None
) -> None:
    identifier = b"wgsextract-bin-quality"
    suffix = 1
    while identifier in ids:
        identifier = f"wgsextract-bin-quality.{suffix}".encode()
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
                f"{input_stem(source)}_{scheme}{'.fastq.gz' if fastq else source.suffix.lower()}",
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
    table = translate_table(ranges)
    read_threads, _, write_threads = split_pipeline_threads(
        configured_compression_threads(), (1, 1, 2), caps=(None, 1, None)
    )
    if fastq:
        records = _fastq_records(sources, table)
        try:
            sample = sample_quality(
                (seq, qual, before, after) for _, seq, qual, before, after in records
            )
        finally:
            records.close()
    else:
        verify_dependencies(["samtools"])
        with _sam_reader(sources[0], ref, read_threads, sample=True) as reader:
            sample = sample_quality(
                record
                for record in _sam_records(reader, table)
                if not record[2].startswith(b"@")
            )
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
    if len(sample.levels) <= 8:
        raise WGSExtractError(
            f"Input is already binned ({len(sample.levels)} sampled quality levels, eight or fewer); binning would save little. No output written."
        )
    inputs = [
        {"path": str(path), "sha256": _digest(path), "size_bytes": path.stat().st_size}
        for path in sources
    ]
    try:
        with _stage_outputs(outputs, protected) as staged:
            if fastq:
                with ExitStack() as stack:
                    writers = [
                        stack.enter_context(
                            pysam.BGZFile(
                                str(cast(IO[bytes], output).name), "wb", index=None
                            )
                        )
                        for output in staged
                    ]
                    for index, _, _, _, after in _fastq_records(sources, table):
                        writers[index].write(after)
            else:
                _rewrite_alignment(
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
    except (OSError, FastqArchiveError, ValueError) as exc:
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

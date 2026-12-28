"""Read-name repair for SAM streams and BAM/CRAM files."""

import argparse
import io
import logging
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path
from typing import TextIO

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._runtime import checkpoint
from wgsextract_cli.api._specs.reads import ReadsRepairParams
from wgsextract_cli.commands._messages.repair import LOG_MESSAGES
from wgsextract_cli.commands._repair_common import (
    _record_repair,
    _refuse_json_in_pipe_mode,
    _stage_repair,
    _tail,
)
from wgsextract_cli.core.alignment.publication import (
    guard_alignment_output,
)
from wgsextract_cli.core.dependency_checks import verify_dependencies
from wgsextract_cli.core.output_location import single_output_path
from wgsextract_cli.core.paths import expand_path
from wgsextract_cli.core.process_registry import is_sigpipe
from wgsextract_cli.core.ref_library.assets import input_stem
from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
from wgsextract_cli.core.resource_policy import (
    configured_compression_threads,
    samtools_thread_args,
    split_pipeline_threads,
)
from wgsextract_cli.core.utils import (
    WGSExtractError,
    popen,
)
from wgsextract_cli.core.variant_files import calculate_bam_md5

# Records between cancellation checks in the stream copies.
_CHECK_EVERY = 10_000


def repair_bam(args: argparse.Namespace) -> None:
    if _input_was_explicit(args) and args.input:
        _cli_repair_bam(args)
        return
    # Pipe mode: samtools view -h in.bam | wgsextract reads repair | samtools view -b
    _refuse_json_in_pipe_mode()
    logging.info(LOG_MESSAGES["repair_bam"])
    repair_bam_stream(sys.stdin, sys.stdout)


def repair_bam_file(params: ReadsRepairParams) -> None:
    """Stream samtools view -h | repair | samtools view -b without temp SAM files."""
    input_path = expand_path(params.input)
    if not Path(input_path).is_file():
        raise WGSExtractError(f"Input BAM/CRAM does not exist: {input_path}")
    verify_dependencies(["samtools"])
    name = f"{input_stem(input_path)}_repaired.bam"
    output_path = single_output_path(input_path, params.output, params.outdir, name)
    guard_alignment_output(output_path, input_path, fmt="bam")

    cram_opt: list[str] = []
    if input_path.lower().endswith(".cram"):
        md5 = calculate_bam_md5(input_path, None)
        ref_arg = expand_path(params.ref) if params.ref else None
        ref = ReferenceLibrary(ref_arg, md5, input_path=input_path).fasta or ref_arg
        if not ref or not Path(ref).is_file():
            from wgsextract_cli.core.ref_library.needs import missing_reference_error

            raise missing_reference_error(
                "reads repair on CRAM",
                input_path=input_path,
                signature=md5,
                ref=ref_arg,
            )
        guard_alignment_output(output_path, ref, fmt="bam")
        cram_opt = ["-T", ref]

    read_t, _, write_t = split_pipeline_threads(
        configured_compression_threads(), (1, 1, 2), caps=(None, 1, None)
    )
    with (
        _stage_repair(output_path, ".bam") as staged,
        tempfile.TemporaryFile() as read_err,
        tempfile.TemporaryFile() as write_err,
        ExitStack() as cleanup,
    ):
        reader = popen(
            [
                "samtools",
                "view",
                "-h",
                *samtools_thread_args(read_t),
                *cram_opt,
                input_path,
            ],
            stdout=subprocess.PIPE,
            stderr=read_err,
        )
        cleanup.callback(_reap_repair_process, reader)
        writer = popen(
            ["samtools", "view", "-b", *samtools_thread_args(write_t), "-"],
            stdin=subprocess.PIPE,
            stdout=staged,
            stderr=write_err,
        )
        cleanup.callback(_reap_repair_process, writer)
        assert reader.stdout is not None and writer.stdin is not None
        counts = (0, 0)
        try:
            with (
                io.TextIOWrapper(
                    reader.stdout, encoding="utf-8", errors="replace"
                ) as sam_in,
                io.TextIOWrapper(writer.stdin, encoding="utf-8") as sam_out,
            ):
                counts = repair_bam_stream(sam_in, sam_out)
        except BrokenPipeError:
            pass  # The writer exited early; its exit status says why.
        read_code, write_code = reader.wait(), writer.wait()
        if write_code or read_code:
            # A failed reader leaves the writer an empty or truncated stream,
            # and a failed writer kills the reader with SIGPIPE; report the cause.
            reader_failed = read_code and not is_sigpipe(read_code)
            label, code, err = (
                ("samtools view -h", read_code, read_err)
                if reader_failed or not write_code
                else ("samtools view -b", write_code, write_err)
            )
            raise WGSExtractError(
                f"FTDNA BAM repair failed in {label} (exit {code}): {_tail(err)}"
            )
    _record_repair(output_path, "repaired_alignment", counts)
    logging.info("Repaired FTDNA BAM written to %s", output_path)


def _reap_repair_process(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        proc.kill()
    proc.wait()
    if proc.stdout is not None:
        proc.stdout.close()
    if proc.stdin is not None:
        proc.stdin.close()


def repair_bam_stream(input_stream: TextIO, output_stream: TextIO) -> tuple[int, int]:
    """Copy SAM text, replacing spaces in read names; returns the record count
    and how many records were changed."""
    records = repaired = 0
    for line in input_stream:
        if line.startswith("@"):
            output_stream.write(line)
            continue
        records += 1
        if not records % _CHECK_EVERY:
            checkpoint()
        fields = line.rstrip("\n").split("\t")
        if fields and " " in fields[0]:
            fields[0] = fields[0].replace(" ", ":")
            repaired += 1
        output_stream.write("\t".join(fields) + "\n")
    return records, repaired


def _input_was_explicit(args: argparse.Namespace) -> bool:
    explicit_dests = getattr(args, "_explicit_dests", None)
    if explicit_dests is None:
        return bool(getattr(args, "input", None))
    return "input" in explicit_dests


_cli_repair_bam = cli_handler(ReadsRepairParams, repair_bam_file)

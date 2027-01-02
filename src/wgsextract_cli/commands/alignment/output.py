"""Shared streamed alignment writing, indexing and output validation."""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from wgsextract_cli.core.alignment.minimap2_index import SavedIndex

from wgsextract_cli.commands._extract_helpers import cleanup_files
from wgsextract_cli.core.alignment.fastq import (
    check_primary_reads,
    discarded_read_count,
    warn_discarded_reads,
)
from wgsextract_cli.core.alignment.metadata import read_group_fields
from wgsextract_cli.core.alignment.profiles import output_profile_options
from wgsextract_cli.core.alignment.publication import (
    refuse_output_aliases,
    retired_alignment_indexes,
)
from wgsextract_cli.core.alignment.read_group_values import validate_read_group_value
from wgsextract_cli.core.alignment.sambamba import run_sam_index
from wgsextract_cli.core.alignment.samtools_commands import (
    get_sam_sort_cmd,
    indexed_output,
    samtools_sort_resources,
    written_index,
)
from wgsextract_cli.core.atomic_output import atomic_output, atomic_outputs_enabled
from wgsextract_cli.core.output_checks import record_alignment_output
from wgsextract_cli.core.resource_policy import (
    samtools_thread_args,
    split_pipeline_threads,
)
from wgsextract_cli.core.results import current_result, warn
from wgsextract_cli.core.temp_directory import configured_temp_directory
from wgsextract_cli.core.utils import (
    WGSExtractError,
    run_command,
    run_pipeline,
)


def record_alignment(out_path: str, aligner: str, ref: str) -> None:
    """Register an aligner's BAM/CRAM and its record counts on the result."""
    current_result().set_reference(ref)
    counts = record_alignment_output(
        out_path, hint="check that the input reads are not empty."
    )
    current_result().add_metrics(aligner=aligner, **counts)


def _sort_and_mark_stages(
    out_path: str,
    *,
    threads: str,
    memory: str,
    fmt: str,
    ref: str,
    output_profile: str = "default",
    input_bytes: int | None = None,
) -> list[list[str]]:
    """samtools fixmate | sort | markdup, writing and indexing out_path. The
    sorted stream goes straight into markdup uncompressed, so the output is
    written once. fixmate reads the aligner's output directly: it keeps mates
    together."""
    directory = configured_temp_directory()
    tmp = str(Path(directory, "align")) if directory else f"{out_path}.tmp"
    out_fmt = ["-O", "CRAM", "--reference", ref] if fmt == "CRAM" else ["-O", "BAM"]
    if fmt == "CRAM":
        out_fmt += output_profile_options(output_profile)
    fixmate_t, raw_sort_t, markdup_t = split_pipeline_threads(
        threads, (1, 2, 3), caps=(2, None, None)
    )
    sort_threads, sort_mem = samtools_sort_resources(
        str(raw_sort_t), memory, input_bytes=input_bytes
    )
    return [
        ["samtools", "fixmate", *samtools_thread_args(fixmate_t), "-m", "-u", "-", "-"],
        [
            "samtools",
            "sort",
            *samtools_thread_args(sort_threads),
            "-m",
            sort_mem,
            "-u",
            "-T",
            tmp,
            "-",
        ],
        [
            "samtools",
            "markdup",
            *samtools_thread_args(markdup_t),
            "-T",
            tmp,
            *out_fmt,
            "--write-index",
            "-",
            indexed_output(out_path),
        ],
    ]


def _index_output(path: str, threads: str = "1") -> None:
    index = written_index(path)
    refuse_output_aliases([index], [path], input_indexes=False)
    if atomic_outputs_enabled():
        with atomic_output(index, retire_indexes=False) as staged:
            run_sam_index(path, threads=threads, index=staged)
    else:
        run_sam_index(path, threads=threads)


def run_streamed_alignment(
    align_cmd: Sequence[object],
    out_path: str,
    *,
    threads: str,
    memory: str,
    fmt: str,
    ref: str,
    duplicates: str | None,
    upstream: list[Sequence[object]] | None = None,
    expected_reads: int | None = None,
    exact_reads: int | None = None,
    staged_mode: bool = False,
    retire_fastqs: Sequence[str] = (),
    read_length: float | None = None,
    output_profile: str = "default",
    compression_threads: str | None = None,
    dense_sa: Path | None = None,
    index_suffixes: Sequence[str] = (),
    discarded_fastq: Path | None = None,
    input_bytes: int | None = None,
    before_write: Callable[[], None] | None = None,
    before_replace: Callable[[], None] | None = None,
    finalize: Callable[[], None] | None = None,
    saved_index: SavedIndex | None = None,
    sort_total_threads: bool = False,
) -> None:
    """Run the aligner (after any upstream stages feeding it), mark duplicates
    (with duplicate_marker's choice, or not at all for long reads: None), sort,
    and write the output with its index (written_index): the last samtools
    stage indexes as it writes, which saves reading the whole output again."""
    from wgsextract_cli.core.atomic_output import safe_output

    partial = [out_path, written_index(out_path)]
    if staged_mode:
        from wgsextract_cli.core.staged_alignment import (
            run_staged_alignment,
            staged_output_directory,
        )

        if not index_suffixes:
            raise WGSExtractError(
                "Staged alignment requires the selected index suffixes"
            )
        workspace = None

        def check_replacement() -> None:
            nonlocal workspace
            if before_replace is None:
                return
            try:
                before_replace()
            except BaseException:
                if workspace is not None:
                    # Invalidated inputs must not resume completed parts, even
                    # if removing the rest of the workspace fails partway.
                    (workspace / "alignment.json").unlink(missing_ok=True)
                    (workspace / "parts.json").unlink(missing_ok=True)
                    shutil.rmtree(workspace)
                    workspace = None
                raise

        try:
            target = Path(out_path)
            with staged_output_directory(target) as work:
                with atomic_output(
                    target,
                    staging_directory=work,
                    preserve_permissions=True,
                    before_replace=check_replacement,
                    finalize=finalize,
                ) as staged:
                    workspace = run_staged_alignment(
                        [*(upstream or []), list(align_cmd)],
                        out_path,
                        staged,
                        memory=memory,
                        threads=threads,
                        compression_threads=compression_threads,
                        fmt=fmt,
                        ref=ref,
                        retire_fastqs=retire_fastqs,
                        read_length=read_length,
                        expected_reads=expected_reads,
                        output_profile=output_profile,
                        dense_sa=dense_sa,
                        index_suffixes=index_suffixes,
                        discarded_fastq=discarded_fastq,
                        before_write=before_write,
                    )
                    if exact_reads is not None:
                        check_primary_reads(staged, exact_reads, ref, threads=threads)
                try:
                    shutil.rmtree(workspace)
                except OSError as error:
                    logging.warning(
                        "Could not remove staged workspace %s: %s", workspace, error
                    )
        except BaseException:
            if workspace is not None:
                warn(
                    "staged_alignment_retained",
                    f"Staged checkpoints retained in {workspace}; rerun unchanged inputs to resume.",
                    workspace=str(workspace),
                )
            raise
        return
    # A saved index can change while the mapper reads it. Keep the output
    # private until both checks succeed, including on non-atomic realign runs.
    with (
        atomic_output(out_path, before_replace=before_replace, finalize=finalize)
        if saved_index
        else safe_output(out_path, before_replace=before_replace, finalize=finalize)
    ) as staged:
        stages: list[Sequence[object]] = [*(upstream or []), list(align_cmd)]
        if duplicates == "markdup":
            logging.info("Marking duplicates with samtools markdup...")
            stages += _sort_and_mark_stages(
                staged,
                threads=threads,
                memory=memory,
                fmt=fmt,
                ref=ref,
                output_profile=output_profile,
                input_bytes=input_bytes,
            )
        else:
            sort = get_sam_sort_cmd(
                staged,
                threads,
                memory,
                fmt=fmt,
                reference=ref,
                write_index=True,
                input_bytes=input_bytes,
                total_threads=sort_total_threads,
            )
            if fmt == "CRAM":
                sort += output_profile_options(output_profile)
            if duplicates == "samblaster":
                logging.info("Using samblaster for marking duplicates...")
                stages.append(["samblaster"])
            stages.append(sort)
        obsolete = (
            retired_alignment_indexes(Path(out_path)) if staged == out_path else ()
        )
        if before_write is not None:
            before_write()
        for index in obsolete:
            index.unlink(missing_ok=True)
        with cleanup_files(on_failure=partial, preserve_outputs=staged != out_path):
            with saved_index.mapping(ref) if saved_index else nullcontext():
                run_pipeline(
                    stages,
                    description="Alignment",
                    heartbeat=True,
                    expected_reads=expected_reads,
                )
            warn_discarded_reads(discarded_read_count(discarded_fastq))
            if exact_reads is not None:
                check_primary_reads(staged, exact_reads, ref, threads=threads)


def _ensure_read_group_sample(path: str, sample: str, ref: str) -> None:
    """Add SM:<sample> to read groups without one (header only, in place)."""
    validate_read_group_value("Read group sample", sample)
    cram = ["-T", ref] if path.endswith(".cram") else []
    header = run_command(
        ["samtools", "view", "-H", *cram, path], capture_output=True
    ).stdout
    lines = header.splitlines()
    fixed = [
        line + f"\tSM:{sample}"
        if (fields := read_group_fields(line)) is not None and "SM" not in dict(fields)
        else line
        for line in lines
    ]
    if fixed == lines:
        return
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", suffix=".sam", dir=str(Path(path).parent), delete=False
    ) as new_header:
        new_header.write("\n".join(fixed) + "\n")
    try:
        if path.endswith(".cram"):
            run_command(["samtools", "reheader", "-i", new_header.name, path])
        else:
            with atomic_output(
                path, preserve_permissions=True, private_staging=True
            ) as staged:
                flags = (
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
                )
                fd = os.open(staged, flags, 0o600)
                with os.fdopen(fd, "wb") as out:
                    run_command(
                        ["samtools", "reheader", new_header.name, path], stdout=out
                    )
                if not Path(staged).stat().st_size:
                    raise WGSExtractError(
                        f"Reheadering alignment did not produce a non-empty {path}"
                    )
                staged_index = Path(written_index(staged))
                run_sam_index(staged, index=staged_index)
                if not staged_index.is_file() or not staged_index.stat().st_size:
                    raise WGSExtractError(
                        f"Indexing reheadered alignment did not produce {written_index(path)}"
                    )
    finally:
        Path(new_header.name).unlink(missing_ok=True)
    logging.info(f"Added the sample name {sample} to the read groups of {path}.")

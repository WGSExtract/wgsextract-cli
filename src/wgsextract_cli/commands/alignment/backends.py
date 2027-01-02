"""Alignment backends helpers."""

from __future__ import annotations

# PEP 810 (Python 3.15+): defer backend imports at their actual use sites.
__lazy_modules__ = [
    "wgsextract_cli.core.ultima",
]

import logging
import os
import subprocess
import tempfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import wgsextract_cli.core.ultima as ultima
from wgsextract_cli.core.alignment.fastq import (
    check_primary_reads,
)
from wgsextract_cli.core.alignment.memory import (
    ONT_BATCH_ARGS,
    available_memory,
    check_mapping_memory,
    estimate_mapping_memory,
    needs_small_ont_batch,
    windows_available_commit,
)
from wgsextract_cli.core.alignment.metadata import get_bam_header
from wgsextract_cli.core.alignment.profiles import (
    output_profile_options,
)
from wgsextract_cli.core.alignment.publication import (
    publish_alignment,
    refuse_output_aliases,
    retired_alignment_indexes,
)
from wgsextract_cli.core.alignment.read_counts import fastq_input_statistics
from wgsextract_cli.core.alignment.read_group_values import validate_read_group_value
from wgsextract_cli.core.alignment.samtools_commands import (
    get_sam_sort_cmd,
    indexed_output,
    regular_files_bytes,
    validate_crai_order,
    written_index,
)
from wgsextract_cli.core.atomic_output import (
    atomic_outputs_enabled,
    safe_output,
)
from wgsextract_cli.core.bgzf import has_bgzf_eof
from wgsextract_cli.core.chunked_alignment import ChunkedAlignment
from wgsextract_cli.core.command_messages.align import LOG_MESSAGES
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.native_aligners import (
    AlignerCommand,
    find_native_aligner,
    native_gpu_preference,
    on_windows_x64,
)
from wgsextract_cli.core.native_support import require_native_tool
from wgsextract_cli.core.paths import java_local_path
from wgsextract_cli.core.resource_estimates import (
    estimate_resources,
    preflight_resources,
)
from wgsextract_cli.core.resource_policy import stage_thread_plan
from wgsextract_cli.core.temp_directory import configured_temp_directory
from wgsextract_cli.core.utils import (
    STDIN_PIPE_PATH,
    UsageError,
    WGSExtractError,
    can_write_to_stdin_pipe,
    run_command,
    run_pipeline,
)

from .._extract_helpers import cleanup_files
from .output import (
    _index_output,
    record_alignment,
    run_streamed_alignment,
)
from .read_groups import (
    _ultima_read_group,
    read_group,
    read_group_platform,
    read_type_description,
    ultima_read_groups,
)
from .reads import (
    LONG_READ_TAGS,
    _is_alignment_file,
    _long_read_length,
    long_read_mapper_input,
)
from .selection import (
    _PBMM2_PRESETS,
    _minimap2_preset,
    is_long_read,
)

if TYPE_CHECKING:
    pass

from .common import (
    BWA_BATCH_BASES,
    AlignJob,
    StreamingMemoryUnavailable,
    _AlignSetup,
    duplicate_marker,
)
from .preparation import (
    _bwa_setup,
    _prepare_alignment,
)
from .short_reads import (
    aligner_gpu_bytes,
    streaming_mapping_fits,
)

# Ultima's duplicate marking (Picard MarkDuplicates in flow mode, as in Ultima's
# germline pipeline): single-end reads are duplicates only when both ends
# match, a read trimmed at the adapter (its tm string has an A) having a known end.
ULTIMA_DUPLICATE_ARGS = [
    "--FLOW_MODE", "true",
    "--FLOW_USE_END_IN_UNPAIRED_READS", "true",
    "--FLOW_USE_UNPAIRED_CLIPPED_END", "true",
    "--FLOW_UNPAIRED_END_UNCERTAINTY", "0",
]  # fmt: skip


def align_ultima(
    job: AlignJob,
    cram_opt: list[str] | None = None,
    *,
    before_write: Callable[[], None] | None = None,
) -> None:
    """Align Ultima reads (FASTQ, or a BAM/CRAM: unaligned from the sequencer,
    or aligned, to realign) with BWA-MEM as Ultima's pipeline does. The flow
    tags travel through the FASTQ comment (-C) in each read's own orientation;
    -Y soft-clips supplementary alignments, so every record keeps the whole
    read its tp/t0 arrays describe. Duplicates are marked in flow mode."""
    from wgsextract_cli.core.gatk_engines import resolve_gatk_tool

    gatk_tool, _ = resolve_gatk_tool()
    require_native_tool(gatk_tool)
    setup, aligner = _bwa_setup(job, "Ultima alignment")
    tool = aligner.tool
    reads = setup.r1
    ext = ".cram" if job.format == "CRAM" else ".bam"
    out_path = str(Path(setup.outdir, f"{setup.stem}_aligned{ext}"))
    logging.info(
        LOG_MESSAGES["aligning_reads"].format(
            input=reads, output=out_path, tool=aligner.binary
        )
    )
    aligner.record()
    bwa = [
        *aligner.mem_argv(),
        "-K",
        BWA_BATCH_BASES,
        "-t",
        setup.alignment_threads or setup.threads,
        "-Y",
    ]
    with tempfile.TemporaryDirectory(
        dir=configured_temp_directory() or setup.outdir, prefix=".wgse_ug_"
    ) as tmp:
        stages: list[Sequence[object]] = []
        if reads.lower().endswith((".bam", ".cram")):
            header = get_bam_header(reads, cram_opt)
            tagged = True
            rg_lines = ultima_read_groups(header, job.sample, setup.read_group_stem)
            tags = [*ultima.READ_TAGS, *(["RG"] if rg_lines else [])]
            stages += [
                ["samtools", "view", "-h", "--no-PG", "-F", "0x900"]
                + [*(cram_opt or []), reads],
                ultima.flow_tag_filter(),
                ["samtools", "fastq", "-n", "-T", ",".join(tags), "-"],
            ]
            if rg_lines:
                rg_file = Path(tmp, "read_groups.sam")
                rg_file.write_text(
                    "\n".join(rg_lines) + "\n", encoding="utf-8", newline="\n"
                )
                bwa += ["-H", str(rg_file)]
            else:
                bwa += ["-R", _ultima_read_group(job, setup.read_group_stem, tagged)]
            bwa += ["-C", setup.ref, "-"]
        else:
            tagged = ultima.fastq_has_flow_tags(reads)
            bwa += ["-R", _ultima_read_group(job, setup.read_group_stem, tagged)]
            bwa += [*(["-C"] if tagged else []), setup.ref, reads]
        if not tagged:
            logging.info(
                f"{reads} has no flow tags (tp, t0): variant callers will treat "
                "its alignment as ordinary short reads."
            )
        stages.append(bwa)
        if tagged:
            stages.append(ultima.flow_tag_filter())
        try:
            _sort_and_mark_ultima(
                stages,
                out_path,
                setup,
                job.format,
                tmp,
                output_profile=job.output_profile or "default",
                expected_reads=job.read_count,
                exact_reads=job.exact_reads,
                input_bytes=regular_files_bytes([reads]),
                before_write=before_write,
                before_replace=job.before_replace,
                finalize=job.finalize,
            )
        except (OSError, subprocess.SubprocessError, WGSExtractError) as e:
            raise WGSExtractError(f"{aligner.binary} alignment failed: {e}") from e
    record_alignment(out_path, tool, setup.ref)


@contextmanager
def _staged_with_metrics(
    out_path: str,
    metrics: str,
    *,
    before_replace: Callable[[], None] | None = None,
    finalize: Callable[[], None] | None = None,
) -> Iterator[tuple[str, str]]:
    """Where to write the alignment and its duplicate metrics: with atomic
    outputs, a staging directory whose files are published together."""
    if not atomic_outputs_enabled():
        yield out_path, metrics
        return
    final = Path(out_path)
    with tempfile.TemporaryDirectory(
        dir=final.parent, prefix=".wgse_alignment_"
    ) as work:
        staged = Path(work, f"alignment{final.suffix}")
        staged_metrics = Path(work, "duplicate_metrics.txt")
        yield str(staged), str(staged_metrics)
        if before_replace is not None:
            before_replace()
        publish_alignment(
            staged, final, companions={staged_metrics: Path(metrics)}, finalize=finalize
        )


def _sort_and_mark_ultima(
    stages: list[Sequence[object]],
    out_path: str,
    setup: _AlignSetup,
    fmt: str,
    tmp: str,
    *,
    expected_reads: int | None = None,
    exact_reads: int | None = None,
    output_profile: str = "default",
    input_bytes: int | None = None,
    before_write: Callable[[], None] | None = None,
    before_replace: Callable[[], None] | None = None,
    finalize: Callable[[], None] | None = None,
) -> None:
    """Sort the aligner's output, mark duplicates with Picard's flow mode (GATK/rgatk),
    or samtools markdup when neither is installed, then index."""
    from wgsextract_cli.core.gatk_engines import (
        configured_engine,
        gatk_invocation,
        record_rgatk_certification,
        resolve_gatk_tool,
        rgatk_thread_args,
    )
    from wgsextract_cli.core.tool_catalog import INSTALL_HINTS
    from wgsextract_cli.core.utils import MissingDependencyError

    gatk_tool, is_rgatk = resolve_gatk_tool()
    require_native_tool(gatk_tool)
    if get_tool_path(gatk_tool) is None:
        if configured_engine() == "rgatk":
            raise MissingDependencyError(
                f"rgatk is required for Ultima MarkDuplicates (gatk_engine = 'rgatk'), "
                f"but was not found. {INSTALL_HINTS['rgatk']}"
            )
        logging.warning(
            "GATK isn't installed, so duplicates are marked with samtools markdup, "
            "by where reads start only. Ultima's flow mode also needs their ends "
            "to match; install GATK (see `wgsextract tools`) for it."
        )
        run_streamed_alignment(
            stages[-1],
            out_path,
            threads=setup.threads,
            memory=setup.sort_budget,
            fmt=fmt,
            ref=setup.ref,
            duplicates="markdup",
            upstream=stages[:-1],
            expected_reads=expected_reads,
            exact_reads=exact_reads,
            output_profile=output_profile,
            input_bytes=input_bytes,
            before_write=before_write,
            before_replace=before_replace,
            finalize=finalize,
        )
        return
    sorted_bam = str(Path(tmp, "sorted.bam"))
    metrics = str(Path(setup.outdir, f"{setup.stem}_duplicate_metrics.txt"))
    sort = get_sam_sort_cmd(
        sorted_bam,
        setup.threads,
        setup.sort_budget,
        temp_dir=tmp,
        input_bytes=input_bytes,
    )
    if before_write is not None:
        before_write()
    partial = [out_path, out_path + ".bai", out_path + ".crai", metrics]
    if not atomic_outputs_enabled():
        for index in retired_alignment_indexes(Path(out_path)):
            index.unlink(missing_ok=True)
    with cleanup_files(on_failure=partial, preserve_outputs=atomic_outputs_enabled()):
        with _staged_with_metrics(
            out_path, metrics, before_replace=before_replace, finalize=finalize
        ) as (
            staged,
            staged_metrics,
        ):
            # rgatk renames a temporary file into place, so it can't write to a pipe.
            stream = fmt == "CRAM" and not is_rgatk and can_write_to_stdin_pipe()
            if stream:
                marked = STDIN_PIPE_PATH
            elif fmt == "CRAM":
                marked = java_local_path(str(Path(tmp, "marked.bam")))
            else:
                marked = java_local_path(staged)
            run_pipeline(
                [*stages, sort],
                description="Alignment",
                heartbeat=True,
                expected_reads=expected_reads,
            )
            logging.info(
                f"Marking duplicates in flow mode ({gatk_tool} MarkDuplicates)..."
            )
            if is_rgatk:
                record_rgatk_certification()
            mark = [
                *gatk_invocation(gatk_tool),
                "MarkDuplicates",
                "-I",
                java_local_path(sorted_bam),
                "-O",
                marked,
                "-M",
                java_local_path(staged_metrics),
                "--TMP_DIR",
                java_local_path(tmp),
                "--VALIDATION_STRINGENCY",
                "SILENT",
                *rgatk_thread_args(setup.threads, is_rgatk=is_rgatk),
                *ULTIMA_DUPLICATE_ARGS,
            ]
            encode = [
                "samtools",
                "view",
                "-C",
                "--write-index",
                "-@",
                setup.compression_threads or setup.threads,
                "-T",
                setup.ref,
                *output_profile_options(output_profile),
                "-o",
                indexed_output(staged),
            ]
            if fmt == "CRAM":
                refuse_output_aliases(
                    [written_index(staged)], [staged], input_indexes=False
                )
            if stream:
                run_pipeline(
                    [[*mark, "--COMPRESSION_LEVEL", "0"], [*encode, "-"]],
                    description="Duplicate marking",
                    heartbeat=True,
                    fail_fast=True,
                    first_writes_to_stdin=True,
                )
            else:
                run_command(mark)
            if fmt != "CRAM" and not has_bgzf_eof(staged):
                raise WGSExtractError(
                    f"{gatk_tool} MarkDuplicates wrote an incomplete BAM: its BGZF "
                    "end-of-file block is missing. Output was not published."
                )
            Path(sorted_bam).unlink(missing_ok=True)
            if fmt == "CRAM" and not stream:
                run_pipeline(
                    [[*encode, str(Path(tmp, "marked.bam"))]],
                    description="CRAM encoding",
                    require_full_stream=True,
                )
            if exact_reads is not None:
                check_primary_reads(
                    staged, exact_reads, setup.ref, threads=setup.threads
                )
            if fmt == "CRAM":
                validate_crai_order(Path(written_index(staged)))
            else:
                logging.info(LOG_MESSAGES["indexing_output"])
                _index_output(staged, threads=setup.threads)


def plan_minimap2_index(job: AlignJob, ref: str | None) -> None:
    """Choose before journal lookup; pipes without a journal choose at setup."""
    from wgsextract_cli.core.alignment.minimap2_index import select_index
    from wgsextract_cli.core.results import current_result

    if not ref or job.gpu or job.index_planned:
        return
    job.index_planned = True
    preset = _minimap2_preset(job)
    if preset == "sr" or not any(
        os.path.lexists(f"{ref}.{preset}.mmi{ext}") for ext in ("", ".json")
    ):
        return
    native = find_native_aligner("minimap2", job.native_aligners, probe=True)
    job.saved_index = select_index(ref, preset, native)
    job.index_rejected = job.saved_index is None
    job.small_ont_batch = (
        job.saved_index is not None
        and native is None
        and preset == "map-ont"
        and job.platform in {"ont", "nanopore"}
        and not job.r2
        and needs_small_ont_batch()
    )
    if job.saved_index:
        current_result().provenance.params["minimap2_index"] = (
            job.saved_index.parameters()
        )


def _minimap2_command(
    job: AlignJob,
    ref: str,
    preset: str,
    *,
    threads: str,
    memory: str,
    samblaster: bool,
    reads: int | None,
    read_length: float | None,
    input_bytes: int | None,
) -> AlignerCommand:
    """Use native CUDA gap fills for long reads when the backend fits."""
    native = find_native_aligner("minimap2", job.native_aligners)
    aligner = AlignerCommand("minimap2", native)
    if native is None or not native.minimap2_gpu or preset == "sr":
        return aligner
    windows = on_windows_x64()
    if windows and (
        not native.cuda_available
        or native_gpu_preference(job.prefer_native_gpu) is False
    ):
        return aligner
    gpu = AlignerCommand("minimap2", native, gpu=True)
    gpu_bytes = aligner_gpu_bytes(gpu, ref, reads)

    def needed(gpu_bytes: int) -> int:
        return estimate_mapping_memory(
            ref,
            "minimap2",
            threads=threads,
            alignment_threads=str(
                stage_thread_plan(job.threads, metal=bool(gpu_bytes)).alignment
            ),
            memory=memory,
            samblaster=samblaster,
            reads=reads,
            platform=job.platform,
            read_length=read_length,
            preset=preset,
            saved_index=job.saved_index is not None,
            input_bytes=input_bytes,
            gpu_bytes=gpu_bytes,
        ).total

    # Long reads' estimates add headroom to the GPU's RAM too: compare both.
    with_gpu, cpu_only = needed(gpu_bytes), needed(0)
    available = available_memory()
    commit = windows_available_commit() if windows else None
    if windows and commit is None:
        logging.info(
            "Running %s on the CPU: available Windows commit could not be measured.",
            native.binary,
        )
        return aligner
    if commit is not None and with_gpu > commit:
        logging.info(
            "Running %s on the CPU: CUDA needs %.1f GiB of host memory, "
            "more than the %.1f GiB of Windows commit available.",
            native.binary,
            with_gpu / 1024**3,
            commit / 1024**3,
        )
        return aligner
    if with_gpu > available and (windows or available >= cpu_only):
        logging.info(
            f"Running {native.binary} on the CPU: its GPU backend needs "
            f"{gpu_bytes / 1024**3:.1f} GiB more RAM, and the alignment would "
            f"then need {with_gpu / 1024**3:.1f} GiB, more than the "
            f"{available / 1024**3:.1f} GiB available."
        )
        return aligner
    return gpu


def align_minimap2(
    job: AlignJob,
    *,
    upstream: Sequence[Sequence[object]] = (),
    discarded_fastq: Path | None = None,
    read_paths: list[str] | None = None,
    additional_ram_bytes: int = 0,
    before_write: Callable[[], None] | None = None,
) -> None:
    if is_long_read(job) and job.r2:
        raise UsageError("Long reads are single-end: drop --r2.")
    preset = _minimap2_preset(job)
    setup = _prepare_alignment(
        job,
        ["minimap2", "samtools"],
        "Minimap2 alignment",
        read_paths=read_paths,
        validate_reads=not upstream,
    )

    ext = ".cram" if job.format == "CRAM" else ".bam"
    out_bam = str(Path(setup.outdir, f"{setup.stem}_aligned{ext}"))

    logging.info(
        LOG_MESSAGES["aligning_reads"].format(
            input=read_paths[0] if read_paths else job.r1,
            output=out_bam,
            tool="Minimap2",
        )
    )
    logging.info("Using minimap2 preset %s.", preset)
    duplicates = duplicate_marker(paired=bool(job.r2)) if preset == "sr" else None
    read_files = read_paths or [path for path in (job.r1, job.r2) if path]
    # Pipes and devices report no size; only regular files bound the batches.
    input_bytes = None if upstream else regular_files_bytes(read_files)
    read_count = job.read_count
    if not upstream and read_count is None and duplicates == "samblaster":
        statistics = fastq_input_statistics(setup.r1, job.r2)
        read_count = statistics.reads if statistics is not None else None
    read_length = job.input_reads.read_length if job.input_reads else None
    if read_length is None and preset != "sr" and input_bytes:
        read_length = _long_read_length(setup.r1, job.input_cram_opt or [])
    plan_minimap2_index(job, setup.ref)
    aligner = _minimap2_command(
        job,
        setup.ref,
        preset,
        threads=setup.threads,
        memory=setup.sort_budget,
        samblaster=duplicates == "samblaster",
        reads=read_count,
        read_length=read_length,
        input_bytes=input_bytes,
    )
    plan = stage_thread_plan(job.threads, metal=aligner.gpu)
    plan.record()
    mapper_threads = (
        min(plan.alignment, job.alignment_threads)
        if job.alignment_threads is not None
        else plan.alignment
    )
    setup = setup._replace(alignment_threads=str(mapper_threads))
    gpu_bytes = aligner_gpu_bytes(aligner, setup.ref, read_count)
    from wgsextract_cli.core.alignment.memory import MINIMAP2_BUILD_ADVICE
    from wgsextract_cli.core.alignment.minimap2_index import IndexChanged
    from wgsextract_cli.core.resource_estimates import HostRequirement
    from wgsextract_cli.core.results import current_result, warn

    saved = job.saved_index

    def check_fallback() -> None:
        needed = (
            estimate_mapping_memory(
                setup.ref,
                "minimap2",
                threads=setup.threads,
                alignment_threads=setup.alignment_threads,
                memory=setup.sort_budget,
                samblaster=False,
                preset=preset,
                input_bytes=input_bytes,
                read_length=read_length,
                gpu_bytes=gpu_bytes,
            ).total
            + additional_ram_bytes
        )
        commit = windows_available_commit() if on_windows_x64() else None
        if needed > available_memory() or (commit is not None and needed > commit):
            raise WGSExtractError(
                f"Not enough memory to rebuild from FASTA. {MINIMAP2_BUILD_ADVICE}"
            )
        if job.chunks:
            demand = HostRequirement("realign", job.working_copy_disk, None, 1, None)
            if any(v.short or v.free is None for v in demand.volumes()):
                raise WGSExtractError(
                    "Cannot confirm enough disk space for the private minimap2 index and chunk workspace. Free space or restore the saved index."
                )

    def use_fasta(written: int = 0) -> None:
        nonlocal saved
        if saved is None:
            return
        saved.require_reference(setup.ref)
        warn(
            "minimap2_index_changed",
            f"Cannot reuse {saved.path}. Checking resources to build from the FASTA instead.",
        )
        saved = job.saved_index = None
        job.index_rejected = True
        current_result().provenance.params.pop("minimap2_index", None)
        if job.chunks:
            from wgsextract_cli.core.alignment.memory import reference_bases
            from wgsextract_cli.core.chunked_alignment import private_index_bytes

            # Credit newly committed groups on the output volume only. The
            # private index and any separate scratch still need their full space.
            extra = private_index_bytes(reference_bases(setup.ref))
            job.working_copy_disk = tuple(
                (path, max(0, needed - written) if path == setup.outdir else needed)
                for path, needed in job.working_copy_disk
            ) + ((setup.outdir, extra),)
        check_fallback()

    if saved and (not saved.current(setup.ref) or not saved.compatible(aligner.native)):
        use_fasta()
    if job.index_rejected:
        start = before_write
        # Refuse before touching a resumable workspace. Check again after
        # preflight in case resources changed while preparing the pipeline.
        check_fallback()

        def start_fallback() -> None:
            check_fallback()
            if start:
                start()

        before_write = start_fallback
    small_ont_batch = (
        job.small_ont_batch and saved is not None and aligner.native is None
    )
    # realign checked a chunked alignment's disk space, chunk by chunk.
    if not job.chunks and not upstream:
        preflight_resources(
            lambda: estimate_resources(
                "align",
                input_paths=read_files,
                output_dir=setup.outdir,
                temp_dir=configured_temp_directory(),
                reference=setup.ref,
                threads=setup.threads,
                alignment_threads=setup.alignment_threads,
                memory=setup.sort_budget,
                aligner="minimap2",
                preset=preset,
                saved_index=saved is not None,
                small_ont_batch=small_ont_batch,
                samblaster=duplicates == "samblaster",
                reads=read_count,
                platform=job.platform,
                read_length=read_length,
                output_format=job.format,
                gpu_bytes=gpu_bytes,
            )
        )
    if upstream and not streaming_mapping_fits(
        setup.ref,
        "minimap2",
        threads=setup.threads,
        alignment_threads=setup.alignment_threads,
        memory=setup.sort_budget,
        samblaster=duplicates == "samblaster",
        reads=read_count,
        platform=job.platform,
        read_length=read_length,
        preset=preset,
        saved_index=saved is not None,
        small_ont_batch=small_ont_batch,
        additional_ram_bytes=additional_ram_bytes,
    ):
        raise StreamingMemoryUnavailable("Collation exceeds available alignment RAM")
    check_mapping_memory(
        setup.ref,
        "minimap2",
        threads=setup.threads,
        alignment_threads=setup.alignment_threads,
        memory=setup.sort_budget,
        samblaster=duplicates == "samblaster",
        reads=read_count,
        platform=job.platform,
        read_length=read_length,
        preset=preset,
        saved_index=saved is not None,
        small_ont_batch=small_ont_batch,
        input_bytes=input_bytes,
        additional_ram_bytes=additional_ram_bytes,
        gpu_bytes=gpu_bytes,
    )
    align_cmd = [
        *aligner.argv(),
        "-ax",
        preset,
        "-t",
        setup.alignment_threads or setup.threads,
    ]
    reads = "-" if upstream else setup.r1
    description = job.read_group_description
    if is_long_read(job):
        # Soft clipping keeps SEQ and the modification coordinates consistent.
        align_cmd += ["-Y"]
        read_stages, description = long_read_mapper_input(job, reads)
        if read_stages:
            upstream = read_stages
        # FASTA has no qualities (samtools would invent them) and no tags.
        if upstream:
            align_cmd += ["-y"]
            reads = "-"
    align_cmd += [
        "-R",
        read_group(
            setup.read_group_stem, job.sample, read_group_platform(job), description
        ),
    ]
    if job.chunks and upstream and _is_alignment_file(setup.r1):
        try:
            chunked = ChunkedAlignment(
                input=job.chunk_input or setup.r1,
                output=out_bam,
                chunks=job.chunks,
                reference=setup.ref,
                format=job.format,
                output_profile=job.output_profile or "default",
                threads=setup.threads,
                memory=setup.sort_budget,
                mapper=align_cmd,
                small_ont_batch=small_ont_batch,
                saved_index=saved,
                prepare_private_index=use_fasta,
                compression_threads=setup.compression_threads,
                # Building the index uses no GPU.
                indexer=[
                    *replace(aligner, gpu=False).argv(),
                    *(
                        "-x",
                        preset,
                        "-t",
                        str(stage_thread_plan(job.threads).alignment),
                    ),
                ],
                reads=["samtools", "fastq", "-n", "-T", LONG_READ_TAGS, "-"],
                decode=job.input_cram_opt or [],
                resume=job.resume_chunks,
                restart=job.restart,
                working_copy_disk=job.working_copy_disk,
            ).for_resume()
            if chunked.mapper[0] != align_cmd[0]:
                aligner = AlignerCommand("minimap2")
                if saved:
                    # Recheck the engine and the index rather than relabelling
                    # a native plan's verified snapshot as upstream.
                    upstream_job = replace(
                        job,
                        native_aligners="off",
                        index_planned=False,
                        saved_index=None,
                    )
                    plan_minimap2_index(upstream_job, setup.ref)
                    chunked.saved_index = upstream_job.saved_index
                    chunked.small_ont_batch = upstream_job.small_ont_batch
                    if not chunked.saved_index:
                        use_fasta()
            aligner.announce()
            aligner.record()
            chunked.run(before_write=before_write)
        except (OSError, subprocess.SubprocessError, WGSExtractError) as e:
            raise WGSExtractError(f"{aligner.binary} alignment failed: {e}") from e
        record_alignment(out_bam, "minimap2", setup.ref)
        return
    aligner.announce()
    aligner.record()
    if saved:
        logging.info("Using saved minimap2 index %s.", saved.path)

    def map_reads(start_mapping: Callable[[], None] | None) -> None:
        run_streamed_alignment(
            align_cmd
            + (list(ONT_BATCH_ARGS) if small_ont_batch and saved else [])
            + [str(saved.path) if saved else setup.ref, reads]
            + ([job.r2] if job.r2 and not upstream else []),
            out_bam,
            threads=setup.threads,
            memory=setup.sort_budget,
            fmt=job.format,
            output_profile=job.output_profile or "default",
            ref=setup.ref,
            duplicates=duplicates,
            upstream=list(upstream) or None,
            discarded_fastq=discarded_fastq,
            expected_reads=read_count if upstream else None,
            exact_reads=job.exact_reads,
            before_write=start_mapping,
            before_replace=job.before_replace,
            finalize=job.finalize,
            saved_index=saved,
            input_bytes=regular_files_bytes(read_files) if upstream else input_bytes,
            sort_total_threads=job.sort_threads is not None,
        )

    try:
        try:
            map_reads(before_write)
        except IndexChanged as error:
            if not saved:
                raise
            if input_bytes is None:
                raise WGSExtractError(
                    f"{error} Discarding the alignment. The input cannot be replayed; restart with the original reads."
                ) from error
            logging.warning(
                "%s Discarding the alignment and checking the index for one retry.",
                error,
            )
            if not saved.current(setup.ref, force=True):
                use_fasta()
            map_reads(None)
    except (OSError, subprocess.SubprocessError, WGSExtractError) as e:
        raise WGSExtractError(f"{aligner.binary} alignment failed: {e}") from e
    record_alignment(out_bam, "minimap2", setup.ref)


def align_pbmm2(job: AlignJob) -> None:
    if configured_temp_directory() and not job.gpu:
        raise UsageError(
            "Native pbmm2's internal sorter does not support --tmp-dir. Use --aligner minimap2 or omit the temporary-directory setting."
        )
    if job.r2:
        raise UsageError(
            "PacBio alignment expects single-end BAM/FASTQ input; do not pass --r2."
        )
    if job.format == "CRAM":
        raise UsageError(
            "pbmm2 writes sorted BAM. Convert to CRAM with 'reads convert --to cram' after alignment."
        )
    preset_arg = job.preset or ("subread" if job.platform == "clr" else "ccs")
    if preset_arg not in _PBMM2_PRESETS:
        raise UsageError(
            "PacBio pbmm2 alignment supports --preset map-hifi, map-pb, ccs, or subread."
        )
    preset = _PBMM2_PRESETS[preset_arg]
    setup = _prepare_alignment(
        job, ["pbmm2", "samtools"], "PacBio alignment", samtools_sort=False
    )

    out_bam = str(Path(setup.outdir, f"{setup.stem}_aligned.bam"))
    sample = job.sample or setup.read_group_stem.split(".")[0]
    validate_read_group_value("Read group file stem", setup.read_group_stem)
    validate_read_group_value("--sample", sample)

    logging.info(
        LOG_MESSAGES["aligning_reads"].format(
            input=job.r1, output=out_bam, tool="pbmm2"
        )
    )
    cmd = ["pbmm2", "align", setup.ref, setup.r1, out_bam, "--sort"]
    cmd += [
        "--preset",
        preset,
        "--sample",
        sample,
        "-j",
        setup.alignment_threads or setup.threads,
    ]
    if preset == "SUBREAD" and not job.is_fastq_input:
        cmd.append("--median-filter")
    if job.is_fastq_input:
        cmd.append("--unmapped")
    if setup.r1.lower().endswith((".fastq", ".fastq.gz", ".fq", ".fq.gz")):
        read_type = read_type_description(read_group_platform(job))
        cmd.extend(
            [
                "--rg",
                f"@RG\\tID:{setup.read_group_stem}\\tSM:{sample}"
                + (f"\\tDS:{read_type}" if read_type else ""),
            ]
        )
    try:
        if not atomic_outputs_enabled():
            for index in retired_alignment_indexes(Path(out_bam)):
                index.unlink(missing_ok=True)
        with safe_output(
            out_bam, before_replace=job.before_replace, finalize=job.finalize
        ) as staged:
            cmd[4] = staged
            run_command(cmd)
            if job.exact_reads is not None:
                check_primary_reads(
                    staged, job.exact_reads, setup.ref, threads=setup.threads
                )
            logging.info(LOG_MESSAGES["indexing_output"])
            _index_output(staged, threads=setup.threads)
    except (OSError, subprocess.SubprocessError) as e:
        raise WGSExtractError(f"PacBio alignment failed: {e}") from e
    record_alignment(out_bam, "pbmm2", setup.ref)

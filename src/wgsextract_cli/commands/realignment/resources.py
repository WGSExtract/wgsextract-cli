"""Memory, disk and time planning for realignment."""

import logging
import math
from dataclasses import replace
from pathlib import Path
from typing import Any, NamedTuple

from wgsextract_cli.commands.reads import align as align_cmd
from wgsextract_cli.core.alignment.memory import (
    MINIMAP2_BUILD_ADVICE,
    estimate_mapping_memory,
    least_mapping_memory,
    minimap2_startup_seconds,
    reference_bases,
)
from wgsextract_cli.core.alignment.samtools_commands import (
    parse_memory,
    regular_files_bytes,
    sort_memory,
)
from wgsextract_cli.core.chunked_alignment import (
    ChunkPlan,
    chunked_disk_phases,
    contigs,
)
from wgsextract_cli.core.gatk_engines import resolve_gatk_tool
from wgsextract_cli.core.native_aligners import AlignerCommand
from wgsextract_cli.core.remote_input import (
    input_size,
)
from wgsextract_cli.core.resource_estimates import (
    GIB,
    HostRequirement,
    PreflightEstimate,
    alignment_hours,
    check_host_requirement,
    estimate_resources,
    long_read_alignment_hours,
    long_read_disk,
    preflight_resources,
)
from wgsextract_cli.core.resource_policy import stage_thread_plan
from wgsextract_cli.core.temp_directory import configured_temp_directory
from wgsextract_cli.core.warnings import get_free_space_needed

from ..alignment.short_reads import DiskFallback, disk_fallback, fit_mem3
from .preparation import (
    RealignJob,
)


def _ultima_gatk_available() -> bool:
    tool, _ = resolve_gatk_tool()
    return align_cmd.get_tool_path(tool) is not None


class _ShortReadDisk(NamedTuple):
    collate: int
    fastq: int
    spill: int
    output: int


def _short_read_disk(
    input_path: str,
    need_extract: bool,
    reads: int | None,
    *,
    streaming: bool = False,
) -> _ShortReadDisk:
    file_size = Path(input_path).stat().st_size
    is_cram = input_path.lower().endswith(".cram")

    extract_temp_gb, extract_final_gb = (0, 0)
    if need_extract or streaming:
        extract_temp_gb, extract_final_gb = get_free_space_needed(
            file_size, sort_type="Name", is_cram=is_cram, reads=reads
        )
        if streaming:
            extract_final_gb = 0

    align_temp_gb, align_final_gb = get_free_space_needed(
        file_size, sort_type="Coord", is_cram=is_cram, reads=reads
    )
    logging.debug(
        "Realign disk: extract %d+%d GB, align %d+%d GB (temporary+final).",
        extract_temp_gb,
        extract_final_gb,
        align_temp_gb,
        align_final_gb,
    )
    return _ShortReadDisk(
        extract_temp_gb * GIB,
        extract_final_gb * GIB,
        align_temp_gb * GIB,
        align_final_gb * GIB,
    )


def _disk_requirements(
    input_path: str,
    outdir: str,
    need_extract: bool,
    reads: int | None,
    keep_fastq: bool = False,
    *,
    streaming: bool = False,
) -> list[tuple[str, int]]:
    """The peak disk use (bytes) in each directory a short-read realign writes."""
    collate, fastq, spill, output = _short_read_disk(
        input_path, need_extract, reads, streaming=streaming
    )
    scratch = configured_temp_directory()
    if scratch and Path(scratch).stat().st_dev != Path(outdir).stat().st_dev:
        retained_fastq = fastq if keep_fastq else 0
        staged_fastq = 0 if keep_fastq else fastq
        return [
            (outdir, retained_fastq + output),
            (scratch, staged_fastq + max(collate, spill)),
        ]
    # Collate writes every bucket before it emits a read, then deletes each one as
    # it drains while the sorter's spills grow. Streaming therefore peaks like
    # file extraction without the FASTQs between the two stages.
    return [(outdir, max(collate, fastq + spill + output))]


class _LongReadDisk(NamedTuple):
    spill: int
    output: int
    fastq: int
    chunk_workspace: int
    chunk_phases: tuple[tuple[int, int], ...] = ()


def _long_read_disk(
    input_path: str,
    *,
    output_format: str,
    threads: str,
    memory: str,
    plan: ChunkPlan | None = None,
    sequences: list[tuple[str, int]] | None = None,
    saved_index: bool = False,
) -> _LongReadDisk:
    amount, unit = parse_memory(memory)
    sort_buffer = int(threads) * amount * (GIB if unit == "G" else 1024**2)
    size = input_size(input_path)
    disk = long_read_disk(input_path, size, output_format, sort_buffer)
    spill, output_peak = disk.spill, disk.output
    phases: tuple[tuple[int, int], ...] = ()
    if plan:
        chunk = long_read_disk(input_path, max(plan.sizes), output_format, sort_buffer)

        def group_spill(share: float) -> int:
            group = math.ceil(size * share)
            return long_read_disk(input_path, group, output_format, sort_buffer).spill

        phases = chunked_disk_phases(
            disk.output,
            disk.chunk_groups,
            group_spill,
            chunk.spill,
            plan,
            sequences or [],
            saved_index=saved_index,
        )
        output_peak = max(phase[0] for phase in phases)
        spill = max(phase[1] for phase in phases)
    return _LongReadDisk(
        spill, disk.output, disk.fastq, output_peak - disk.output, phases
    )


def _long_read_disk_requirements(
    input_path: str,
    outdir: str,
    *,
    output_format: str,
    extract: bool,
    threads: str,
    memory: str,
    plan: ChunkPlan | None = None,
    reference: str | None = None,
    done_bytes: int = 0,
    saved_index: bool = False,
) -> list[tuple[str, int]]:
    """Long reads stream into the aligner without a collate: the peak is the
    sorter's spills beside its output, and an extracted FASTQ when kept. A
    chunked alignment (``plan``) spills one chunk at a time, but keeps level-1
    BAM groups of every chunk and the aligner's index of ``reference`` beside
    the output, then sorts one group at a time into the output's format;
    ``done_bytes`` of that are already in its work directory."""
    disk = _long_read_disk(
        input_path,
        output_format=output_format,
        threads=threads,
        memory=memory,
        plan=plan,
        sequences=contigs(reference) if plan and reference else None,
        saved_index=saved_index,
    )
    fastq = disk.fastq if extract else 0
    spill, output = disk.spill, disk.output
    if plan:
        output = max(0, output + disk.chunk_workspace - done_bytes)
    scratch = configured_temp_directory()
    if scratch and Path(scratch).stat().st_dev != Path(outdir).stat().st_dev:
        return [(outdir, output + fastq), (scratch, spill)]
    return [(outdir, spill + output + fastq)]


def _disk_fits(disk: list[tuple[str, int]]) -> bool:
    """Whether every directory's filesystem has room for its share of ``disk``."""
    requirement = HostRequirement("realign", tuple(disk), None, 1, None)
    return not any(volume.short for volume in requirement.volumes())


def _require(
    job: "RealignJob",
    disk: list[tuple[str, int]],
    threads: str,
    needs: "_Needs",
) -> None:
    """Print realign's host requirement and refuse what this computer lacks,
    unless --no-preflight (#690)."""
    check_host_requirement(
        HostRequirement(
            "realign",
            (*(needs.staged_disk or tuple(disk)), *needs.disk),
            needs.memory,
            int(threads),
            needs.hours,
            memory_floor=needs.floor,
            memory_minimum=needs.floor,
        ),
        enforce=not job.no_preflight,
        disk_advice="Free up space or choose an --outdir on a bigger disk.",
        memory_advice="Lower --threads or --memory.",
        memory_alternative=MINIMAP2_BUILD_ADVICE
        if job.index_planned
        and not job.saved_index
        and align_cmd._minimap2_preset(job) in {"map-ont", "map-pb"}
        else "",
    )


def _minimap2_needs(
    job: "align_cmd.AlignJob",
    paths: list[str],
    reference: str | None,
    threads: str,
    memory: str,
    *,
    reads: int | None = None,
    samblaster: bool = False,
    streaming: bool = False,
    additional_ram_bytes: int = 0,
) -> "_Needs":
    """minimap2's RAM at these settings and what it can't run without (its
    index), as align sizes them for the read files ``paths`` (local files
    bound its sort and batches; a URL doesn't), and for long reads the
    approximate hours to realign them. The floor needs the reference's base
    count: a gzipped FASTA's size only bounds it loosely."""
    files = regular_files_bytes(paths)
    resolved = reference if reference and Path(reference).is_file() else None
    preset = align_cmd._minimap2_preset(job)
    options: dict[str, Any] = {
        "samblaster": samblaster,
        "reads": reads,
        "platform": job.platform,
        "preset": preset,
        "input_bytes": None if streaming else files,
        "saved_index": job.saved_index is not None,
    }
    hours = None
    if preset != "sr":
        size = sum(input_size(path) for path in paths)
        hours = (
            long_read_alignment_hours(
                paths[0], size, stage_thread_plan(job.threads).alignment
            )
            + minimap2_startup_seconds(resolved, preset, job.saved_index is not None)
            / 3600
        )
    counted = resolved is not None and (
        reference_bases(resolved) > 0
        or not resolved.lower().endswith((".gz", ".bgz", ".bgzf"))
    )
    try:
        sorting = sort_memory(threads, memory, input_bytes=files, log=False)
        need = estimate_mapping_memory(
            resolved,
            "minimap2",
            threads=threads,
            alignment_threads=str(stage_thread_plan(job.threads).alignment),
            memory=sorting,
            small_ont_batch=job.small_ont_batch,
            **options,
        ).total
        least = (
            least_mapping_memory(resolved, "minimap2", **options) if counted else None
        )
    except (OSError, ValueError) as error:
        logging.debug("minimap2's memory wasn't estimated: %s", error)
        return _Needs(hours=hours)
    return _Needs(
        need + additional_ram_bytes,
        least + additional_ram_bytes if least is not None else None,
        hours,
    )


def _short_read_plan(
    job: RealignJob,
    ref: str,
    *,
    threads: str,
    memory: str,
    samblaster: bool,
    reads: int | None,
    read_length: float | None,
    additional_ram_bytes: int = 0,
) -> tuple[AlignerCommand, str]:
    """How the alignment step will run BWA-MEM on ``ref`` (as _bwa_setup
    chooses), and its sort memory per thread, for checks before extraction."""
    if align_cmd.short_read_tool(job) == "bwa-mem3":
        mem3 = align_cmd.bwa_mem3_command(job)
        command = fit_mem3(
            job,
            mem3,
            ref,
            threads=threads,
            memory=memory,
            samblaster=samblaster,
            reads=reads,
            read_length=read_length,
            additional_ram_bytes=additional_ram_bytes,
            announce=False,
        )
        command = command or mem3
        return command, command.sort_memory(memory)
    return align_cmd.short_read_command(
        job,
        ref,
        threads=threads,
        memory=memory,
        samblaster=samblaster,
        reads=reads,
        read_length=read_length,
        additional_ram_bytes=additional_ram_bytes,
        announce=False,
    )


def try_direct_realign(
    job: RealignJob,
    staged: PreflightEstimate,
    workspace: Path,
    *,
    reference: str,
    outdir: str,
    threads: str,
    memory: str,
    reads: int | None,
    read_length: float | None,
    input_paths: list[str],
    need_extract: bool,
    additional_ram_bytes: int,
    ram_required: bool = True,
) -> DiskFallback | None:
    def cpu_estimate() -> DiskFallback | None:
        cpu, sorting = _short_read_plan(
            replace(job, staging_disk_short=True),
            reference,
            threads=threads,
            memory=memory,
            samblaster=True,
            reads=reads,
            read_length=read_length,
            additional_ram_bytes=additional_ram_bytes,
        )
        direct = estimate_resources(
            "realign",
            input_paths=input_paths,
            output_dir=outdir,
            temp_dir=configured_temp_directory(),
            reference=reference,
            threads=threads,
            alignment_threads=str(stage_thread_plan(job.threads).alignment),
            memory=sorting,
            aligner=cpu.memory_model,
            reads=reads,
            read_length=read_length,
            platform=job.platform,
            additional_ram_bytes=additional_ram_bytes,
            dense_sa_bytes=cpu.dense_sa_bytes,
            keep_fastq=job.keep_fastq,
            extract_fastq=need_extract,
            fastq_dir=outdir if job.keep_fastq else configured_temp_directory(),
            output_format=job.format,
            output_profile=job.output_profile or "default",
        )
        # The actual admission check also uses the legacy input-size guard.
        disk = _disk_requirements(
            job.input,
            outdir,
            need_extract,
            reads,
            job.keep_fastq,
            streaming=bool(additional_ram_bytes),
        )
        disk.extend(
            (r.paths[0], r.components["reference_indexes"])
            for r in direct.resources
            if r.paths and "reference_indexes" in r.components
        )
        return DiskFallback(cpu, sorting, direct) if _disk_fits(disk) else None

    return disk_fallback(
        job, staged, workspace, cpu_estimate, ram_required=ram_required
    )


class _Needs(NamedTuple):
    """An alignment's RAM at its settings and what it can't run without (its
    floor), each None when not estimated, its approximate hours, and disk it
    needs beyond the alignment's (reference indexes to build)."""

    memory: int | None = None
    floor: int | None = None
    hours: float | None = None
    disk: tuple[tuple[str, int], ...] = ()
    staged_disk: tuple[tuple[str, int], ...] = ()


def _report_resource_estimates(
    job: RealignJob,
    reference: str | None,
    outdir: str,
    threads: str,
    memory: str,
    reads: int | None,
    *,
    input_paths: list[str],
    need_extract: bool,
    paired: bool,
    read_length: float | None = None,
    additional_ram_bytes: int = 0,
) -> _Needs:
    """Report the alignment's resource estimates; return its RAM and time."""
    chosen: list[AlignerCommand] = []
    floors: list[int] = []

    def estimate() -> PreflightEstimate:
        effective_threads = threads
        alignment_threads = str(stage_thread_plan(job.threads).alignment)
        samblaster = align_cmd.duplicate_marker(paired=paired) == "samblaster"
        resolved = reference if reference and Path(reference).is_file() else None
        tool = align_cmd.short_read_tool(job)
        # As align lowers it for what the reads can fill (#781).
        filled = sort_memory(
            threads,
            memory,
            input_bytes=regular_files_bytes([p for p in input_paths if p]),
            log=False,
        )
        sorting = align_cmd.short_read_sort_memory(tool, filled, log=False)
        gpu_bytes = dense_sa_bytes = 0
        staged = False
        if resolved:
            # The aligner that will run, bwa-mem3 standing in included.
            aligner, sorting = _short_read_plan(
                job,
                resolved,
                threads=threads,
                memory=filled,
                samblaster=samblaster,
                reads=reads,
                read_length=read_length,
                additional_ram_bytes=additional_ram_bytes,
            )
            chosen.append(aligner)
            alignment_threads = str(
                stage_thread_plan(job.threads, metal=aligner.gpu).alignment
            )
            tool = aligner.memory_model
            gpu_bytes = align_cmd.aligner_gpu_bytes(aligner, resolved, reads)
            dense_sa_bytes = aligner.dense_sa_bytes
            staged = aligner.staged
        workspace = (
            align_cmd.workspace_path(
                align_cmd.aligned_output_path(
                    outdir,
                    input_paths[0],
                    input_paths[1]
                    if not need_extract and len(input_paths) > 1
                    else None,
                    job.format,
                )
            )
            if staged
            else None
        )
        reported = estimate_resources(
            "realign",
            input_paths=[path for path in input_paths if path],
            output_dir=outdir,
            temp_dir=configured_temp_directory(),
            reference=resolved,
            threads=effective_threads,
            alignment_threads=alignment_threads,
            memory=sorting,
            aligner=tool,
            samblaster=samblaster,
            reads=reads,
            platform=job.platform,
            read_length=read_length,
            additional_ram_bytes=additional_ram_bytes,
            gpu_bytes=gpu_bytes,
            dense_sa_bytes=dense_sa_bytes,
            staged=staged,
            keep_fastq=job.keep_fastq,
            staged_workspace=str(workspace) if workspace else None,
            output_format=job.format,
            output_profile=job.output_profile or "default",
            extract_fastq=need_extract,
            fastq_dir=outdir if job.keep_fastq else configured_temp_directory(),
            duplicate_marking=(
                "gatk-flow"
                if job.platform == "ultima" and _ultima_gatk_available()
                else None
            ),
        )

        if workspace and resolved:
            fallback = try_direct_realign(
                job,
                reported,
                workspace,
                reference=resolved,
                outdir=outdir,
                threads=threads,
                memory=filled,
                reads=reads,
                read_length=read_length,
                input_paths=input_paths,
                need_extract=need_extract,
                additional_ram_bytes=additional_ram_bytes,
                ram_required=chosen[0].gpu,
            )
            if fallback:
                chosen[0], sorting, reported = fallback
                tool = fallback.command.memory_model
                gpu_bytes = 0
                dense_sa_bytes = fallback.command.dense_sa_bytes
                staged = False
        if resolved and reference_bases(resolved) > 0:
            # Without the reference's size (its .fai or BWA's .ann) a
            # human reference stands in, even for a tiny one.
            floors.append(
                least_mapping_memory(
                    resolved,
                    tool,
                    memory=sorting,
                    samblaster=samblaster,
                    reads=reads,
                    platform=job.platform,
                    read_length=read_length,
                    gpu_bytes=gpu_bytes,
                    dense_sa_bytes=dense_sa_bytes,
                    staged=staged,
                )
            )
        return reported

    reported = preflight_resources(estimate)
    # BWA builds a missing index beside the reference before it aligns.
    indexes = tuple(
        (row.paths[0], row.components["reference_indexes"])
        for row in (reported.resources if reported else ())
        if row.paths and "reference_indexes" in row.components
    )
    ram = (
        next(
            (r.estimated_bytes for r in reported.resources if r.resource == "memory"),
            None,
        )
        if reported
        else None
    )
    engine = chosen[0].engine if chosen else align_cmd.short_read_tool(job)
    count = reads
    if count is None:
        # As estimate_resources infers it from the input's size.
        size = sum(input_size(path) for path in input_paths if path)
        cram = bool(input_paths) and input_paths[0].lower().endswith(".cram")
        count = math.ceil(size / (12 if cram else 80))
    length = read_length or (300 if job.platform == "ultima" else 150)
    hours = alignment_hours(
        engine,
        bool(chosen and chosen[0].gpu),
        count * length,
        stage_thread_plan(job.threads, metal=bool(chosen and chosen[0].gpu)).alignment,
    )
    staged_disk = (
        tuple(
            (row.paths[0], row.estimated_bytes)
            for row in (reported.resources if reported else ())
            if row.resource == "disk" and row.paths and row.estimated_bytes is not None
        )
        if chosen and chosen[0].staged
        else ()
    )
    return _Needs(
        ram,
        floors[0] if floors else None,
        hours,
        () if staged_disk else indexes,
        staged_disk,
    )


def _extracted_alignment_needs(
    job: RealignJob,
    target: str | None,
    outdir: str,
    threads: str,
    memory: str,
    reads: int | None,
    read_length: float | None,
    minimap2: bool,
) -> _Needs:
    if minimap2:
        return _minimap2_needs(
            job,
            [job.input],
            target,
            threads,
            memory,
            reads=reads,
            samblaster=align_cmd.duplicate_marker(paired=True) == "samblaster",
        )
    return _report_resource_estimates(
        job,
        target,
        outdir,
        threads,
        memory,
        reads,
        input_paths=[job.input],
        need_extract=True,
        paired=True,
        read_length=read_length,
    )

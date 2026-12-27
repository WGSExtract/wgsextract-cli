"""Resource planning for alignment, realignment and sorting."""

import json
import math
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from ._resource_inputs import (
    BAM_BYTES_PER_READ,
    CRAM_BYTES_PER_READ,
    FASTQ_BYTES_PER_READ,
    GIB,
    SORT_BYTES_PER_READ,
    LongReadDisk,
    ResourceEstimate,
    long_read_index_applies,
)
from ._resource_operation import DiskDemand, OperationEstimate
from .alignment import memory as alignment_memory
from .alignment.samtools_commands import SORT_OVERHEAD_BYTES
from .ref_library.metadata_io import read_fai_lengths


def estimate_alignment(
    *,
    reference: str | None,
    threads: str,
    alignment_threads: str | None,
    memory: str,
    aligner: str,
    preset: str | None,
    saved_index: bool,
    small_ont_batch: bool,
    reads: int | None,
    platform: str | None,
    read_length: float | None,
    output_format: str,
    output_profile: str,
    samblaster: bool,
    extract_fastq: bool,
    fastq_dir: str | None,
    temp_dir: str | None,
    output_dir: str,
    duplicate_marking: Literal["samblaster", "markdup", "gatk-flow"] | None,
    additional_ram_bytes: int,
    gpu_bytes: int,
    dense_sa_bytes: int,
    staged: bool,
    keep_fastq: bool,
    retire_fastqs: tuple[str, ...],
    staged_workspace: str | None,
    size: int | None,
    disk_reads: int | None,
    cram_input: bool,
    long_read: LongReadDisk | None,
    notes: list[str],
    disk_space: Callable[[str], tuple[object, int | None]],
) -> OperationEstimate:
    demands: list[DiskDemand] = []
    staged_phases: list[list[DiskDemand]] | None = None
    if not reference:
        notes.append(
            "Reference unresolved: RAM uses the human-reference fallback; reference-index disk is unknown."
        )
    mapping = alignment_memory.estimate_mapping_memory(
        reference,
        aligner,
        threads=threads,
        alignment_threads=alignment_threads,
        memory=memory,
        samblaster=samblaster and duplicate_marking != "gatk-flow",
        reads=reads,
        platform=platform,
        read_length=read_length,
        preset=preset,
        saved_index=saved_index,
        small_ont_batch=small_ont_batch,
        input_bytes=size if aligner == "minimap2" else None,
        gpu_bytes=gpu_bytes,
        dense_sa_bytes=dense_sa_bytes,
        staged=staged,
    )
    if gpu_bytes:
        notes.append(
            f"Working memory includes {gpu_bytes / 1024**3:.1f} GiB for the "
            "aligner's GPU backend (Metal or CUDA)."
        )
    if dense_sa_bytes:
        notes.append(
            f"Index memory includes {dense_sa_bytes / 1024**3:.1f} GiB for "
            "wgse-bwa's dense suffix-array file."
        )
    if aligner == "minimap2" and saved_index:
        notes.append(
            f"minimap2 loads a verified {preset} index. Sorting and mapping buffers still need memory."
        )
        if small_ont_batch:
            notes.append("minimap2 maps ONT reads in batches of 10 million bases.")
    elif aligner == "minimap2":
        notes.append(
            f"minimap2 builds its {preset or 'largest (sr)'} index in memory each "
            "run; working memory is its build peak or its mapping batches."
        )
    if aligner == "minimap2" and preset not in (None, "sr"):
        seconds = alignment_memory.minimap2_startup_seconds(
            reference, preset, saved_index
        )
        notes.append(f"Estimated minimap2 index startup: {seconds:.1f} seconds.")
    if aligner == "bwa":
        length = (
            read_length
            if read_length is not None
            else (300 if platform == "ultima" else 150)
        )
        notes.append(
            f"BWA working memory uses {platform or 'short-read'} / {length:g} bp "
            f"({'sampled/provided' if read_length is not None else 'fallback'}), "
            "fixed -K 100000000; thread budgets follow the resolved stage plan."
        )
    memory_components = dict(zip(mapping._fields, mapping, strict=True))
    if additional_ram_bytes:
        memory_components["collation"] = additional_ram_bytes
        notes.append(
            "Streamed FASTQ collation overlaps the alignment pipeline; its "
            "spills drain as the sorter's grow, within the temporary estimate."
        )
    if reads is None and (aligner != "minimap2" or samblaster):
        notes.append(
            "Alignment RAM uses the D3 680-million-read unknown-count fallback."
        )
    output = (
        None
        if disk_reads is None
        else disk_reads
        * (CRAM_BYTES_PER_READ if output_format == "CRAM" else BAM_BYTES_PER_READ)
    )
    temporary = None if disk_reads is None else disk_reads * SORT_BYTES_PER_READ
    if staged and disk_reads is not None:
        scale = max(1, (read_length or 150) / 150)
        # Read-once raw checkpoints are written at BAM level 1: the HG002 35x
        # calibration's 108 bytes per read, raised by level 1's measured 11.6%
        # (#1130) and rounded up for planning.
        raw_bytes_per_read = 125
        raw = math.ceil(disk_reads * raw_bytes_per_read * scale)
        parts = math.ceil(disk_reads * 115 * scale)
        merge_group = min(parts, math.ceil(64 * 2_000_000 * 115 * scale))
        scratch = 2 * GIB
        temporary = raw + parts + scratch
        place = temp_dir or output_dir
        fq: list[tuple[str, str, int | None]] = (
            [
                (
                    fastq_dir or output_dir,
                    "extracted_fastqs",
                    disk_reads * FASTQ_BYTES_PER_READ,
                )
            ]
            if extract_fastq
            else []
        )
        staged_retained = fq if keep_fastq else []
        staged_phases = [
            [*fq, (place, "raw_alignment", raw)],
            [
                *staged_retained,
                (place, "raw_alignment", raw),
                (place, "sorted_parts", parts),
                (place, "rolling_sort", scratch),
            ],
            [
                *staged_retained,
                (place, "sorted_parts", parts),
                (place, "merge_generation", merge_group),
            ],
            [
                *staged_retained,
                (place, "sorted_parts", parts),
                (output_dir, "output", output),
            ],
        ]
        if extract_fastq:
            from wgsextract_cli.core.warnings import get_free_space_needed

            spill, final = get_free_space_needed(
                size or 0, sort_type="Name", is_cram=cram_input, reads=disk_reads
            )
            staged_phases.insert(
                0,
                [
                    (place, "extraction_collate", spill * GIB),
                    (fastq_dir or output_dir, "extracted_fastqs", final * GIB),
                ],
            )
        if staged_workspace:
            work = Path(staged_workspace)
            checkpoint = work / "parts.json"
            complete = False
            if checkpoint.is_file():
                try:
                    saved_parts = json.loads(checkpoint.read_text(encoding="utf-8"))
                    complete = (
                        isinstance(saved_parts, dict)
                        and saved_parts.get("complete") is True
                    )
                except (OSError, ValueError):
                    pass
            if complete:
                staged_phases = [
                    fq,
                    [*staged_retained, (place, "merge_generation", merge_group)],
                    [*staged_retained, (output_dir, "output", output)],
                ]
            elif (work / "alignment.json").is_file() and (
                work / "unsorted.bam"
            ).is_file():
                credit = (work / "unsorted.bam").stat().st_size
                for phase in staged_phases:
                    phase.append((str(work), "existing_checkpoint", -credit))
        for path in retire_fastqs:
            if Path(path).is_file():
                for phase in staged_phases[1:]:
                    phase.append((path, "retired_fastqs", -Path(path).stat().st_size))
        notes.append(
            "Staged alignment peaks are per phase, not concurrent sums: alignment "
            "has no samblaster/sort; compressed marked parts replace the raw BAM "
            "before final merge. Generated FASTQs retire after alignment unless kept. "
            f"Disk allows {raw_bytes_per_read}/115 bytes per short input read for "
            "the level-1 raw BAM and marked checkpoints, and 2 GiB rolling scratch "
            "(HG002 35x calibration; the raw BAM's 108 raised for level 1)."
        )
        from wgsextract_cli.core.staged_alignment import safety_reserve

        reserve = safety_reserve(reads)
        for phase in staged_phases:
            devices: set[object] = set()
            for path in (place, output_dir):
                device, _ = disk_space(path)
                if device not in devices:
                    phase.append((path, "disk_safety_reserve", reserve))
                    devices.add(device)
    if long_read is not None:
        output, temporary = long_read.output, long_read.spill
        notes.append(
            "Long-read disk scales with the input's size: minimap2 -Y keeps "
            "each supplementary alignment's full read and tags."
        )
    if duplicate_marking == "gatk-flow":
        if disk_reads is not None:
            retained = (
                disk_reads * BAM_BYTES_PER_READ * (2 if output_format == "CRAM" else 1)
            )
            temporary = max(temporary or 0, retained)
        notes.append(
            "GATK flow duplicate marking includes retained sorted/marked BAMs."
        )
    if extract_fastq:
        demands.append(
            (
                fastq_dir or output_dir,
                "extracted_fastqs",
                long_read.fastq
                if long_read is not None
                else None
                if disk_reads is None
                else disk_reads * FASTQ_BYTES_PER_READ,
            )
        )
    index_suffixes = {
        "bwa": (".bwt", ".sa", ".pac", ".ann", ".amb"),
        "bwa-mem2": (".0123", ".bwt.2bit.64", ".pac", ".ann", ".amb"),
        "bwa-mem3": (".bwt.2bit.64", ".pac", ".ann", ".amb"),
        "bwa-mem3-compact": (".bwt.2bit.64", ".pac", ".ann", ".amb"),
        "wgse-bwa-mem2": (".bwt.2bit.64", ".pac", ".ann", ".amb"),
    }
    if reference and aligner in index_suffixes:
        suffixes = index_suffixes[aligner]
        if not all(Path(reference + suffix).is_file() for suffix in suffixes):
            demands.append(
                (
                    str(Path(reference).parent),
                    "reference_indexes",
                    (
                        alignment_memory.estimate_mapping_memory(
                            reference,
                            aligner,
                            threads=threads,
                            memory=memory,
                            samblaster=samblaster,
                            reads=reads,
                        ).index_resident
                        if staged
                        else mapping.index_resident
                    )
                    * 2,
                )
            )
            notes.append(
                "Missing reference indexes include an additional build-space allowance."
            )
    commit: list[ResourceEstimate] = []
    if sys.platform == "win32" and aligner == "bwa" and not staged:
        limits = alignment_memory.windows_commit_limits()
        need = mapping.bwa_commit(gpu_bytes, additional_ram_bytes)
        commit.append(
            ResourceEstimate(
                "commit",
                need.total,
                limits.shared,
                {**memory_components, "cuda_device": need.device},
            )
        )
        if limits.process is not None:
            commit.append(
                ResourceEstimate(
                    "process commit",
                    need.largest_process,
                    limits.process,
                    {"largest_process": need.largest_process},
                )
            )
        if limits.job_unknown:
            notes.append(
                "The Windows job limit is unknown. Preflight uses system commit "
                "and any memory allowance reported by the launcher."
            )
        elif limits.job is not None:
            notes.append(
                f"The Windows job has {limits.job / GIB:.2f} GiB of commit left "
                "after counting all processes in the job."
            )
    return OperationEstimate(
        memory_components,
        output,
        temporary,
        demands,
        staged_phases,
        long_read_index_lengths=(
            tuple(read_fai_lengths(reference).values()) if reference else ()
        )
        if long_read_index_applies(aligner, preset, output_format)
        else None,
        commit=tuple(commit),
    )


def estimate_sort(
    sort_memory: int, disk_reads: int | None, output_format: str
) -> OperationEstimate:
    memory_components = {"sort": sort_memory, "overhead": SORT_OVERHEAD_BYTES}
    output = (
        None
        if disk_reads is None
        else disk_reads
        * (CRAM_BYTES_PER_READ if output_format == "CRAM" else BAM_BYTES_PER_READ)
    )
    temporary = None if disk_reads is None else disk_reads * SORT_BYTES_PER_READ
    return OperationEstimate(memory_components, output, temporary)

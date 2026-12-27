"""Memory and disk estimates for alignment, conversion and variant calling."""

import math
from collections.abc import Sequence
from typing import Literal

from . import conversion_resources as _conversion
from ._resource_alignment import estimate_alignment, estimate_sort
from ._resource_callers import estimate_bcftools, estimate_deepvariant, estimate_gatk
from ._resource_inputs import (
    GIB,
    Operation,
    PostprocessPlan,
    PreflightEstimate,
    ResourceEstimate,
    _disk_space,
    _input_size,
    long_read_disk,
)
from ._resource_operation import DiskDemand, OperationEstimate
from .alignment import memory as alignment_memory
from .alignment.samtools_commands import parse_memory


def estimate_resources(
    operation: Operation,
    *,
    input_paths: Sequence[str],
    output_dir: str,
    reference: str | None = None,
    threads: str = "1",
    alignment_threads: str | None = None,
    memory: str = "512M",
    aligner: str = "bwa",
    preset: str | None = None,
    saved_index: bool = False,
    small_ont_batch: bool = False,
    reads: int | None = None,
    platform: str | None = None,
    read_length: float | None = None,
    output_format: str = "BAM",
    output_profile: str = "default",
    samblaster: bool = True,
    extract_fastq: bool = False,
    fastq_dir: str | None = None,
    temp_dir: str | None = None,
    gatk_staging_dir: str | None = None,
    gatk_region_staging: bool = True,
    region: str | None = None,
    duplicate_marking: Literal["samblaster", "markdup", "gatk-flow"] | None = None,
    parallel: bool = False,
    gatk_workers: int = 1,
    additional_ram_bytes: int = 0,
    gpu_bytes: int = 0,
    dense_sa_bytes: int = 0,
    inference_batch_size: int = 1024,
    deepvariant_model: str = "WGS",
    postprocess_plan: PostprocessPlan | None = None,
    available_ram: int | None = None,
    deepvariant_native: bool = False,
    deepvariant_native_version: str | None = None,
    bcftools_contigs: dict[str, int] | None = None,
    alignment_header: str | None = None,
    staged: bool = False,
    keep_fastq: bool = False,
    retire_fastqs: tuple[str, ...] = (),
    staged_workspace: str | None = None,
    reference_evidence: bool = False,
    gvcf_contigs: dict[str, int] | None = None,
    gvcf_workers: int = 0,
) -> PreflightEstimate:
    """Estimate a resolved command without creating files or running tools.

    ``bcftools_contigs`` is the caller's resolved parallel plan (empty for a
    serial fallback); None conservatively infers it from the reference index.
    ``alignment_header`` helps budget full headers without launching metadata
    tools in this read-only API. ``reference_evidence`` adds the disk of
    ``call small``/``call small --variants indel``'s gVCF and its per-contig parts, GATK's gVCF
    and its partition copies, or DeepVariant's gVCF and the memory and work
    it takes. bcftools writes its gVCF in a second pass after the variants;
    ``gvcf_contigs`` and ``gvcf_workers`` are that pass's resolved plan, and the
    larger of the two passes sets the memory.

    ``reads`` counts individual reads, not pairs. Callers may provide a cheap
    FASTQ sample/indexed count. Otherwise disk uses a conservative byte-size
    fallback; alignment RAM retains the D3 model's explicit unknown-count budget.
    ``deepvariant_native_version`` is the already-probed installed version;
    unknown versions retain the pre-0.4.2 gVCF memory allowance.
    Regional operations retain whole-input disk bounds, not guessed coverage.
    Callers that already planned DeepVariant's postprocess_variants pass that
    ``postprocess_plan`` and the ``available_ram`` it was sized against (for
    example capped by Docker's VM); otherwise both are derived here.
    """
    count = int(threads)
    if (
        count < 1
        or gatk_workers < 1
        or (reads is not None and reads < 0)
        or additional_ram_bytes < 0
        or inference_batch_size < 1
    ):
        raise ValueError(
            "threads/workers/batch size must be positive and reads/additional RAM nonnegative"
        )
    amount, unit = parse_memory(memory)
    sort_buffer = count * amount * (GIB if unit == "G" else 1024**2)
    sort_memory = math.ceil(sort_buffer * 1.25)
    size = _input_size(input_paths)
    cram_input = bool(input_paths) and input_paths[0].lower().endswith(".cram")
    bam_input = bool(input_paths) and input_paths[0].lower().endswith(".bam")
    notes = [
        "Conservative estimates, not allocations or hard limits; existing inputs are excluded."
    ]
    if region:
        notes.append("Regional disk estimates use the whole input as an upper bound.")
    long_read = (
        long_read_disk(input_paths[0], size, output_format, sort_buffer)
        if operation in {"align", "realign"}
        and aligner == "minimap2"
        and preset not in {None, "sr"}
        and size is not None
        else None
    )
    disk_reads = reads
    if disk_reads is None and size is not None and long_read is None:
        bytes_per_read = 12 if cram_input else (80 if bam_input else 70)
        disk_reads = math.ceil(size / bytes_per_read)
        notes.append(
            "Disk read count inferred from input bytes; compression and read lengths vary."
        )
    available_memory: int | None = available_ram
    if available_memory is None:
        try:
            available_memory = alignment_memory.available_memory()
        except OSError:
            available_memory = None
    if operation in {"align", "realign"}:
        estimate = estimate_alignment(
            reference=reference,
            threads=threads,
            alignment_threads=alignment_threads,
            memory=memory,
            aligner=aligner,
            preset=preset,
            saved_index=saved_index,
            small_ont_batch=small_ont_batch,
            reads=reads,
            platform=platform,
            read_length=read_length,
            output_format=output_format,
            output_profile=output_profile,
            samblaster=samblaster,
            extract_fastq=extract_fastq,
            fastq_dir=fastq_dir,
            temp_dir=temp_dir,
            output_dir=output_dir,
            duplicate_marking=duplicate_marking,
            additional_ram_bytes=additional_ram_bytes,
            gpu_bytes=gpu_bytes,
            dense_sa_bytes=dense_sa_bytes,
            staged=staged,
            keep_fastq=keep_fastq,
            retire_fastqs=retire_fastqs,
            staged_workspace=staged_workspace,
            size=size,
            disk_reads=disk_reads,
            cram_input=cram_input,
            long_read=long_read,
            notes=notes,
            disk_space=_disk_space,
        )
    elif operation == "sort":
        estimate = estimate_sort(sort_memory, disk_reads, output_format)
    elif operation in {"to-bam", "to-cram"}:
        memory_components, output, memory_unknown = _conversion.conversion_resources(
            count, disk_reads, reference, region, operation, notes
        )
        estimate = OperationEstimate(
            memory_components, output, memory_unknown=memory_unknown
        )
    elif operation == "deepvariant":
        estimate = estimate_deepvariant(
            count=count,
            size=size,
            reference=reference,
            region=region,
            inference_batch_size=inference_batch_size,
            deepvariant_model=deepvariant_model,
            postprocess_plan=postprocess_plan,
            available_memory=available_memory,
            reference_evidence=reference_evidence,
            output_dir=output_dir,
            deepvariant_native=deepvariant_native,
            deepvariant_native_version=deepvariant_native_version,
            notes=notes,
        )
    elif operation == "gatk":
        estimate = estimate_gatk(
            cram_input=cram_input,
            region=region,
            gatk_region_staging=gatk_region_staging,
            gatk_staging_dir=gatk_staging_dir,
            output_dir=output_dir,
            disk_reads=disk_reads,
            size=size,
            gatk_workers=gatk_workers,
            reference_evidence=reference_evidence,
            notes=notes,
        )
    else:
        estimate = estimate_bcftools(
            operation,
            count=count,
            reference=reference,
            region=region,
            parallel=parallel,
            bcftools_contigs=bcftools_contigs,
            gvcf_contigs=gvcf_contigs,
            gvcf_workers=gvcf_workers,
            available_memory=available_memory,
            alignment_header=alignment_header,
            disk_reads=disk_reads,
            reference_evidence=reference_evidence,
            output_dir=output_dir,
            temp_dir=temp_dir,
            size=size,
            notes=notes,
        )
    disks, phases = _disk_estimates(estimate, output_dir, temp_dir)
    resources = [
        ResourceEstimate(
            "memory",
            None if estimate.memory_unknown else sum(estimate.memory.values()),
            available_memory,
            estimate.memory,
        ),
        *disks,
        *estimate.commit,
    ]
    if operation in {"align", "realign"} and not reference:
        resources.append(ResourceEstimate("disk", None, None, {}))
    return PreflightEstimate(operation, tuple(resources), tuple(notes), phases)


def _disk_estimates(
    estimate: OperationEstimate, output_dir: str, temp_dir: str | None
) -> tuple[list[ResourceEstimate], tuple[tuple[DiskDemand, ...], ...]]:
    output, temporary, indexes = estimate.output, estimate.temporary, estimate.indexes
    demands, staged_phases = estimate.demands, estimate.staged_phases
    final_demands = [
        (output_dir, "output", output),
        (output_dir, "indexes", indexes),
        (
            temp_dir or output_dir,
            "temporary",
            temporary,
        ),
    ]
    if staged_phases is None:
        demands += final_demands
    else:
        demands = [entry for entry in demands if entry[1] != "extracted_fastqs"]
        for phase in staged_phases:
            phase.append((output_dir, "indexes", indexes))
    grouped: dict[object, tuple[int | None, dict[str, int], list[str], bool]] = {}
    for path, component, needed in demands:
        if needed == 0:
            continue
        device, available = _disk_space(path)
        if device not in grouped:
            grouped[device] = (available, {}, [], False)
        old_available, components, paths, unknown = grouped[device]
        if path not in paths:
            paths.append(path)
        if needed is not None:
            components[component] = components.get(component, 0) + needed
        free = (
            min(old_available, available)
            if old_available is not None and available is not None
            else None
        )
        grouped[device] = (free, components, paths, unknown or needed is None)
    if staged_phases is not None:
        for phase in staged_phases:
            totals: dict[object, int | None] = {}
            for path, _, needed in phase:
                device, available = _disk_space(path)
                if device not in grouped:
                    grouped[device] = (available, {}, [], False)
                old_available, components, paths, unknown = grouped[device]
                if path not in paths:
                    paths.append(path)
                total = totals.get(device, 0)
                totals[device] = (
                    None if total is None or needed is None else total + needed
                )
                free = (
                    min(old_available, available)
                    if old_available is not None and available is not None
                    else None
                )
                grouped[device] = (free, components, paths, unknown or needed is None)
            for device, total in totals.items():
                if total is not None:
                    grouped[device][1]["staged_peak"] = max(
                        grouped[device][1].get("staged_peak", 0), total
                    )
    resources = [
        ResourceEstimate(
            "disk",
            None if unknown else sum(components.values()),
            available,
            components,
            tuple(paths),
        )
        for available, components, paths, unknown in grouped.values()
    ]
    phases = (
        tuple((*demands, *phase) for phase in staged_phases)
        if staged_phases is not None
        else ()
    )
    return resources, phases

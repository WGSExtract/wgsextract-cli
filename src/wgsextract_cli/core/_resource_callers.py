"""Resource planning for variant callers."""

import math
import re
import zlib

from ._resource_inputs import (
    _BCFTOOLS_GVCF_BYTES_PER_READ,
    _BCFTOOLS_PART_HEADER_BYTES,
    _BCFTOOLS_VCF_BYTES_PER_READ,
    BAM_BYTES_PER_READ,
    BCFTOOLS_OVERHEAD_BYTES,
    DV_GVCF_PER_INPUT_BYTE,
    GATK_GVCF_BYTES_PER_READ,
    GATK_WORKER_BYTES,
    GIB,
    GVCF_COPIES,
    NATIVE_DV_BASE_BYTES,
    NATIVE_DV_CONTIG_BYTES_PER_BASE,
    NATIVE_DV_EXAMPLES_PER_INPUT_BYTE,
    NATIVE_DV_GVCF_BYTES_PER_BASE,
    NATIVE_DV_GVCF_TEMPORARY_PER_INPUT_BYTE,
    NATIVE_DV_INFERENCE_BYTES_PER_EXAMPLE,
    NATIVE_DV_PHASE_MERGE_BYTES_PER_INPUT_BYTE,
    NATIVE_DV_RECORD_BYTES_PER_BASE,
    NATIVE_DV_STREAMED_GVCF_BYTES_PER_BASE,
    NATIVE_DV_THREAD_BYTES,
    Operation,
    PostprocessPlan,
    bcftools_batches,
    bcftools_memory,
    bcftools_workers,
    dv_calling_regions,
    plan_dv_postprocess,
)
from ._resource_operation import DiskDemand, OperationEstimate
from .native_support import is_arm64_docker_host
from .ref_library.assets import read_fai_lengths
from .resource_volumes import reference_evidence_demands


def estimate_deepvariant(
    *,
    count: int,
    size: int | None,
    reference: str | None,
    region: str | None,
    inference_batch_size: int,
    deepvariant_model: str,
    postprocess_plan: PostprocessPlan | None,
    available_memory: int | None,
    reference_evidence: bool,
    output_dir: str,
    deepvariant_native: bool,
    deepvariant_native_version: str | None,
    notes: list[str],
) -> OperationEstimate:
    if deepvariant_native:
        streamed_gvcf = bool(
            deepvariant_model == "WGS"
            and deepvariant_native_version
            and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", deepvariant_native_version)
            and tuple(map(int, deepvariant_native_version.split("."))) >= (0, 4, 2)
        )
        gvcf_bytes_per_base = (
            NATIVE_DV_STREAMED_GVCF_BYTES_PER_BASE
            if streamed_gvcf
            else NATIVE_DV_GVCF_BYTES_PER_BASE
        )
        calling = dv_calling_regions(
            read_fai_lengths(reference) if reference else {}, region
        )
        contig_bases: dict[str, int] = {}
        for contig, start, end in calling or []:
            contig_bases[contig] = contig_bases.get(contig, 0) + end - start
        memory_components = {
            "largest_sequential_stage": max(
                NATIVE_DV_BASE_BYTES + count * NATIVE_DV_THREAD_BYTES,
                NATIVE_DV_BASE_BYTES
                + inference_batch_size * NATIVE_DV_INFERENCE_BYTES_PER_EXAMPLE,
                NATIVE_DV_BASE_BYTES
                + math.ceil(
                    sum(contig_bases.values())
                    * (
                        NATIVE_DV_RECORD_BYTES_PER_BASE
                        + (gvcf_bytes_per_base if reference_evidence else 0)
                    )
                    + max(contig_bases.values(), default=0)
                    * NATIVE_DV_CONTIG_BYTES_PER_BASE
                ),
                NATIVE_DV_BASE_BYTES
                + (
                    math.ceil((size or 0) * NATIVE_DV_PHASE_MERGE_BYTES_PER_INPUT_BYTE)
                    if deepvariant_model == "ONT_R104"
                    else 0
                ),
            ),
            "driver_headroom": GIB,
        }
        notes.append(
            "wgse-deepvariant runs make_examples, call_variants (memory set "
            "by --batch-size) and postprocess_variants (one contig at a "
            "time) one after another: allow for the largest."
        )
        if reference_evidence:
            if streamed_gvcf:
                notes.append(
                    "wgse-deepvariant 0.4.2+ spools resolved gVCF calls; memory "
                    "still grows with all serialized CVOs and the largest "
                    "contig. Allow 0.5 extra bytes per called base, with margin "
                    "above the cap-limited whole-genome measurement."
                )
            else:
                notes.append(
                    "For an unmeasured native model, wgse-deepvariant before "
                    "0.4.2 or an unknown version, "
                    "allow for every contig's gVCF calls in memory: ~5 more "
                    "bytes per called base (~15 GiB for a genome)."
                )
        output = None if size is None else math.ceil(size / 10)
        temporary = (
            None
            if size is None
            else math.ceil(
                size
                * (
                    NATIVE_DV_EXAMPLES_PER_INPUT_BYTE
                    + (
                        NATIVE_DV_GVCF_TEMPORARY_PER_INPUT_BYTE
                        if reference_evidence
                        else 0
                    )
                )
            )
        )
    else:
        arm64 = is_arm64_docker_host()
        inference = 2 * GIB + math.ceil(
            (30 if arm64 else 14) * GIB * inference_batch_size / 1024
        )
        sharded = count * (2 if arm64 else 1) * GIB
        # run_deepvariant postprocesses WES in one sequential pass (--cpus 0).
        regions = (
            None
            if deepvariant_model == "WES"
            else dv_calling_regions(
                read_fai_lengths(reference) if reference else {}, region
            )
        )
        plan = postprocess_plan or (
            None
            if regions is None
            else plan_dv_postprocess(regions, count, available_memory)
        )
        memory_components = {
            "largest_sequential_stage": max(
                inference, sharded, plan.peak_bytes if plan else 0
            ),
            "driver_headroom": GIB,
        }
        notes.append(
            "DeepVariant WGS uses sequential stages: allow for the largest of "
            "TensorFlow inference, concurrent make_examples shards and "
            "postprocess_variants partition sorts, not their sum. "
            "Reducing --threads does not remove the default inference memory floor; "
            "other models/checkpoints may require more RAM."
        )
        if regions is None and deepvariant_model != "WES":
            notes.append(
                "postprocess_variants RAM is unknown without a reference .fai."
            )
        elif plan is not None:
            notes.append(
                f"postprocess_variants: {plan.cpus} workers over {plan.partitions} "
                f"partitions, up to {plan.worker_bytes / GIB:.2f} GiB each "
                "(calibrated on 30x Ultima call density)."
            )
        output = None if size is None else math.ceil(size / 10)
        temporary = size
        notes.append(
            "DeepVariant temporary disk allows one input-sized pileup/intermediate "
            "working set; actual coverage and candidate density can change it."
        )
    demands: list[DiskDemand] = []
    if reference_evidence:
        gvcf_bytes = None if size is None else math.ceil(size * DV_GVCF_PER_INPUT_BYTE)
        demands.append((output_dir, "reference_evidence", gvcf_bytes))
    return OperationEstimate(memory_components, output, temporary, demands)


def estimate_gatk(
    *,
    cram_input: bool,
    region: str | None,
    gatk_region_staging: bool,
    gatk_staging_dir: str | None,
    output_dir: str,
    disk_reads: int | None,
    size: int | None,
    gatk_workers: int,
    reference_evidence: bool,
    notes: list[str],
) -> OperationEstimate:
    demands: list[DiskDemand] = []
    memory_components = {"caller": gatk_workers * GATK_WORKER_BYTES}
    notes.append(
        "GATK RAM is a heuristic; Java heap and flow-mode settings can change its peak."
    )
    if cram_input and region and gatk_region_staging:
        demands.append(
            (
                gatk_staging_dir or output_dir,
                "regional_bam",
                None if disk_reads is None else disk_reads * BAM_BYTES_PER_READ,
            )
        )
    output = None if size is None else math.ceil(size / 10)
    estimate = OperationEstimate(
        memory_components, output, None if output is None else 2 * output, demands
    )
    if reference_evidence:
        gvcf_bytes = (
            None
            if disk_reads is None
            else math.ceil(disk_reads * GATK_GVCF_BYTES_PER_READ)
        )
        demands += reference_evidence_demands(
            output_dir, gatk_staging_dir, gvcf_bytes, GVCF_COPIES
        )
    if gatk_workers > 1:
        # Shards coexist with the gathered output.
        demands += [
            (gatk_staging_dir or output_dir, "scatter_parts", output),
            (gatk_staging_dir or output_dir, "scatter_indexes", estimate.indexes),
        ]
    return estimate


def estimate_bcftools(
    operation: Operation,
    *,
    count: int,
    reference: str | None,
    region: str | None,
    parallel: bool,
    bcftools_contigs: dict[str, int] | None,
    gvcf_contigs: dict[str, int] | None,
    gvcf_workers: int,
    available_memory: int | None,
    alignment_header: str | None,
    disk_reads: int | None,
    reference_evidence: bool,
    output_dir: str,
    temp_dir: str | None,
    size: int | None,
    notes: list[str],
) -> OperationEstimate:
    demands: list[DiskDemand] = []
    contigs = read_fai_lengths(reference) if reference else {}
    selected = contigs if bcftools_contigs is None else bcftools_contigs
    unknown_parallel = (
        parallel
        and count > 1
        and not region
        and bcftools_contigs is None
        and not contigs
    )
    active = parallel and count > 1 and not region and len(selected) > 1
    batches = bcftools_batches(selected, min(count, len(selected))) if active else []
    if contigs or selected:
        workers = (
            bcftools_workers(selected, min(count, len(batches)), available_memory)
            if batches
            else 1
        )
        callers = bcftools_memory(selected if batches else contigs or selected, workers)
        notes.append(
            "bcftools RAM allows 256 MiB per contig worker plus the contig's "
            "sequence; calling uses fewer workers when less is available."
        )
    else:
        callers = (count if unknown_parallel else 1) * GIB
        notes.append(
            "bcftools RAM allows 1 GiB per contig worker without a reference index."
        )
    if gvcf_contigs:
        # The gVCF pass runs after the variant pass, with its own worker count.
        callers = max(callers, bcftools_memory(gvcf_contigs, gvcf_workers))
    memory_components = {"callers": callers, "overhead": BCFTOOLS_OVERHEAD_BYTES}
    if operation in _BCFTOOLS_VCF_BYTES_PER_READ:
        reference_header = "".join(
            f"##contig=<ID={name},length={length}>\n"
            for name, length in contigs.items()
        ).encode()
        input_header = (alignment_header or "").encode()
        # Include the complete contig dictionary, not a fixed allowance
        # per shard. Extra room covers INFO/FORMAT declarations and BCF IDs.
        raw_header = (
            2 * len(reference_header)
            + len(input_header)
            + 4 * _BCFTOOLS_PART_HEADER_BYTES
        )
        compressed_header = (
            2 * len(zlib.compress(reference_header + input_header))
            + _BCFTOOLS_PART_HEADER_BYTES
        )
        output = (
            None
            if disk_reads is None
            else max(
                64 * 1024,
                compressed_header,
                math.ceil(disk_reads * _BCFTOOLS_VCF_BYTES_PER_READ[operation]),
            )
        )
        temporary = None if unknown_parallel else 0
        if unknown_parallel:
            notes.append(
                "Parallel bcftools temporary disk is unknown without a "
                "reference index or resolved calling contigs."
            )
        if batches:
            replay = operation == "snp"
            compressed_copies = len(batches) + (3 if replay else 1)
            split_contigs = sum(len(batch) for batch in batches if len(batch) > 1)
            # Split batches, window splices, whole-contig fallback splices,
            # and the reheadering text can coexist until final publication.
            raw_copies = split_contigs + 2 * len(selected) + 1 if replay else 0
            requests = sum(len(name.encode()) + 32 for name in selected)
            temporary = (
                None
                if output is None
                else (8 if replay else 2) * output
                + compressed_copies * compressed_header
                + raw_copies * raw_header
                + requests
            )
            notes.append(
                f"bcftools budgets {len(batches)} compressed batches and "
                f"{raw_copies} possible full uncompressed replay headers "
                f"({raw_header} bytes each)."
            )
        if reference_evidence:
            gvcf = (
                None
                if disk_reads is None
                else max(
                    64 * 1024,
                    math.ceil(disk_reads * _BCFTOOLS_GVCF_BYTES_PER_READ),
                )
            )
            # Per-contig parts coexist with the merged gVCF until it's published.
            demands += [
                (output_dir, "reference_evidence", gvcf),
                (temp_dir or output_dir, "reference_evidence_parts", gvcf),
            ]
        notes.append(
            "bcftools compressed VCF disk uses the HG002 30x envelope "
            "(BAM/CRAM read-count normalization); serial calling writes "
            "directly to output with no parts. Depth, variant burden and "
            "compression vary."
        )
    else:
        output = None if size is None else math.ceil(size / 10)
        temporary = output
    return OperationEstimate(memory_components, output, temporary, demands)

"""Align command orchestration with stable job/helper facade imports."""

from __future__ import annotations

# PEP 810 (Python 3.15+): defer heavy alignment-backend and psutil imports until used.
__lazy_modules__ = [
    "psutil",
    "wgsextract_cli.core.bwa_mem2",
    "wgsextract_cli.core.dense_suffix_array",
    "wgsextract_cli.core.ultima",
]

import logging as logging
import os as os
import shutil as shutil
import subprocess as subprocess
import tempfile as tempfile
from collections.abc import Callable
from collections.abc import Sequence as Sequence
from contextlib import ExitStack as ExitStack
from dataclasses import dataclass as dataclass
from dataclasses import replace as replace
from pathlib import Path as Path
from typing import TYPE_CHECKING as TYPE_CHECKING
from typing import Any as Any
from typing import NamedTuple as NamedTuple

import psutil as psutil

# Keep explicit module imports for PEP 810 matching and facade compatibility.
import wgsextract_cli.core.bwa_mem2 as bwa_mem2  # noqa: F401
import wgsextract_cli.core.dense_suffix_array as dense_suffix_array  # noqa: F401
import wgsextract_cli.core.ultima as ultima  # noqa: F401
from wgsextract_cli.api._specs.reads import ALIGNERS as ALIGNERS
from wgsextract_cli.api._specs.reads import PLATFORMS as PLATFORMS
from wgsextract_cli.api._specs.reads import ReadsAlignParams as ReadsAlignParams
from wgsextract_cli.commands._extract_helpers import cleanup_files as cleanup_files
from wgsextract_cli.commands.alignment.backends import (
    ULTIMA_DUPLICATE_ARGS as ULTIMA_DUPLICATE_ARGS,
)
from wgsextract_cli.commands.alignment.backends import (
    _minimap2_command as _minimap2_command,
)
from wgsextract_cli.commands.alignment.backends import (
    _sort_and_mark_ultima as _sort_and_mark_ultima,
)
from wgsextract_cli.commands.alignment.backends import align_minimap2 as align_minimap2
from wgsextract_cli.commands.alignment.backends import align_pbmm2 as align_pbmm2
from wgsextract_cli.commands.alignment.backends import align_ultima as align_ultima
from wgsextract_cli.commands.alignment.backends import (
    plan_minimap2_index as plan_minimap2_index,
)
from wgsextract_cli.commands.alignment.common import BWA_BATCH_BASES as BWA_BATCH_BASES
from wgsextract_cli.commands.alignment.common import AlignJob as AlignJob
from wgsextract_cli.commands.alignment.common import InputReads as InputReads
from wgsextract_cli.commands.alignment.common import (
    StreamingMemoryUnavailable as StreamingMemoryUnavailable,
)
from wgsextract_cli.commands.alignment.common import _AlignSetup as _AlignSetup
from wgsextract_cli.commands.alignment.common import _Job as _Job
from wgsextract_cli.commands.alignment.common import (
    aligned_output_path as aligned_output_path,
)
from wgsextract_cli.commands.alignment.common import alt_contigs as alt_contigs
from wgsextract_cli.commands.alignment.common import (
    duplicate_marker as duplicate_marker,
)
from wgsextract_cli.commands.alignment.common import (
    ensure_bwa_alt_file as ensure_bwa_alt_file,
)
from wgsextract_cli.commands.alignment.common import (
    ensure_bwa_index as ensure_bwa_index,
)
from wgsextract_cli.commands.alignment.common import (
    ensure_fasta_index as ensure_fasta_index,
)
from wgsextract_cli.commands.alignment.gpu import (
    _GPU_MINIMAP2_PRESETS as _GPU_MINIMAP2_PRESETS,
)
from wgsextract_cli.commands.alignment.gpu import _align_gpu_bwa as _align_gpu_bwa
from wgsextract_cli.commands.alignment.gpu import (
    _align_gpu_minimap2 as _align_gpu_minimap2,
)
from wgsextract_cli.commands.alignment.gpu import _gpu_align as _gpu_align
from wgsextract_cli.commands.alignment.gpu import (
    _gpu_memory_options as _gpu_memory_options,
)
from wgsextract_cli.commands.alignment.gpu import _gpu_output_path as _gpu_output_path
from wgsextract_cli.commands.alignment.gpu import _run_gpu as _run_gpu
from wgsextract_cli.commands.alignment.output import (
    _ensure_read_group_sample as _ensure_read_group_sample,
)
from wgsextract_cli.commands.alignment.output import _index_output as _index_output
from wgsextract_cli.commands.alignment.output import (
    _sort_and_mark_stages as _sort_and_mark_stages,
)
from wgsextract_cli.commands.alignment.output import (
    record_alignment as record_alignment,
)
from wgsextract_cli.commands.alignment.output import (
    run_streamed_alignment as run_streamed_alignment,
)
from wgsextract_cli.commands.alignment.preparation import _bwa_setup as _bwa_setup
from wgsextract_cli.commands.alignment.preparation import (
    _prepare_alignment as _prepare_alignment,
)
from wgsextract_cli.commands.alignment.preparation import (
    _require_unambiguous_library as _require_unambiguous_library,
)
from wgsextract_cli.commands.alignment.preparation import (
    _validated_read_setup as _validated_read_setup,
)
from wgsextract_cli.commands.alignment.read_groups import _RG_PLATFORMS as _RG_PLATFORMS
from wgsextract_cli.commands.alignment.read_groups import (
    _ultima_read_group as _ultima_read_group,
)
from wgsextract_cli.commands.alignment.read_groups import read_group as read_group
from wgsextract_cli.commands.alignment.read_groups import (
    read_group_descriptions as read_group_descriptions,
)
from wgsextract_cli.commands.alignment.read_groups import (
    ultima_read_groups as ultima_read_groups,
)
from wgsextract_cli.commands.alignment.reads import (
    _READ_FILE_SUFFIXES as _READ_FILE_SUFFIXES,
)
from wgsextract_cli.commands.alignment.reads import LONG_READ_TAGS as LONG_READ_TAGS
from wgsextract_cli.commands.alignment.reads import (
    _alignment_file_platform as _alignment_file_platform,
)
from wgsextract_cli.commands.alignment.reads import _cram_reference as _cram_reference
from wgsextract_cli.commands.alignment.reads import (
    _is_alignment_file as _is_alignment_file,
)
from wgsextract_cli.commands.alignment.reads import (
    _long_read_length as _long_read_length,
)
from wgsextract_cli.commands.alignment.reads import (
    _needs_read_extraction as _needs_read_extraction,
)
from wgsextract_cli.commands.alignment.reads import (
    _refuse_short_read_alignment_file as _refuse_short_read_alignment_file,
)
from wgsextract_cli.commands.alignment.reads import (
    _refuse_unreadable_reads as _refuse_unreadable_reads,
)
from wgsextract_cli.commands.alignment.reads import (
    long_read_fastq_command as long_read_fastq_command,
)
from wgsextract_cli.commands.alignment.reads import reads_stem as reads_stem
from wgsextract_cli.commands.alignment.reads import resolve_platform as resolve_platform
from wgsextract_cli.commands.alignment.selection import (
    _LONG_READ_PLATFORMS as _LONG_READ_PLATFORMS,
)
from wgsextract_cli.commands.alignment.selection import (
    _MINIMAP2_PRESET_ALIASES as _MINIMAP2_PRESET_ALIASES,
)
from wgsextract_cli.commands.alignment.selection import _PBMM2_PRESETS as _PBMM2_PRESETS
from wgsextract_cli.commands.alignment.selection import BWA_ALIGNERS as BWA_ALIGNERS
from wgsextract_cli.commands.alignment.selection import (
    PACBIO_PLATFORMS as PACBIO_PLATFORMS,
)
from wgsextract_cli.commands.alignment.selection import (
    _minimap2_preset as _minimap2_preset,
)
from wgsextract_cli.commands.alignment.selection import is_long_read as is_long_read
from wgsextract_cli.commands.alignment.selection import (
    requested_aligner as requested_aligner,
)
from wgsextract_cli.commands.alignment.selection import select_aligner as select_aligner
from wgsextract_cli.commands.alignment.selection import (
    short_read_tool as short_read_tool,
)
from wgsextract_cli.commands.alignment.short_reads import (
    _GPU_HEADROOM_BYTES as _GPU_HEADROOM_BYTES,
)
from wgsextract_cli.commands.alignment.short_reads import (
    _GPU_SORT_MEMORY_STEPS_MIB as _GPU_SORT_MEMORY_STEPS_MIB,
)
from wgsextract_cli.commands.alignment.short_reads import _bwa_gpu_fit as _bwa_gpu_fit
from wgsextract_cli.commands.alignment.short_reads import _gpu_budget as _gpu_budget
from wgsextract_cli.commands.alignment.short_reads import _gpu_name as _gpu_name
from wgsextract_cli.commands.alignment.short_reads import (
    aligner_gpu_bytes as aligner_gpu_bytes,
)
from wgsextract_cli.commands.alignment.short_reads import bwa_index_suffixes
from wgsextract_cli.commands.alignment.short_reads import (
    bwa_mem2_index_ready as bwa_mem2_index_ready,
)
from wgsextract_cli.commands.alignment.short_reads import (
    bwa_mem2_memory_model as bwa_mem2_memory_model,
)
from wgsextract_cli.commands.alignment.short_reads import (
    bwa_mem3_build as bwa_mem3_build,
)
from wgsextract_cli.commands.alignment.short_reads import (
    bwa_mem3_command as bwa_mem3_command,
)
from wgsextract_cli.commands.alignment.short_reads import (
    bwa_mem3_stand_in as bwa_mem3_stand_in,
)
from wgsextract_cli.commands.alignment.short_reads import (
    native_short_read_aligner as native_short_read_aligner,
)
from wgsextract_cli.commands.alignment.short_reads import (
    require_bwa_mem3_index as require_bwa_mem3_index,
)
from wgsextract_cli.commands.alignment.short_reads import (
    short_read_aligner as short_read_aligner,
)
from wgsextract_cli.commands.alignment.short_reads import (
    short_read_command as short_read_command,
)
from wgsextract_cli.commands.alignment.short_reads import (
    short_read_sort_memory as short_read_sort_memory,
)
from wgsextract_cli.commands.alignment.short_reads import (
    stand_in_label as stand_in_label,
)
from wgsextract_cli.commands.alignment.short_reads import (
    streaming_mapping_fits as streaming_mapping_fits,
)
from wgsextract_cli.core.alignment.fastq import (
    check_primary_reads as check_primary_reads,
)
from wgsextract_cli.core.alignment.memory import available_memory as available_memory
from wgsextract_cli.core.alignment.memory import bwa_gpu_memory as bwa_gpu_memory
from wgsextract_cli.core.alignment.memory import (
    check_mapping_memory as check_mapping_memory,
)
from wgsextract_cli.core.alignment.memory import (
    estimate_mapping_memory as estimate_mapping_memory,
)
from wgsextract_cli.core.alignment.metadata import get_bam_header as get_bam_header
from wgsextract_cli.core.alignment.profiles import (
    output_profile_options as output_profile_options,
)
from wgsextract_cli.core.alignment.profiles import (
    validate_output_profile as validate_output_profile,
)
from wgsextract_cli.core.alignment.read_counts import (
    fastq_input_statistics as fastq_input_statistics,
)
from wgsextract_cli.core.alignment.samtools_commands import (
    get_sam_sort_cmd as get_sam_sort_cmd,
)
from wgsextract_cli.core.alignment.samtools_commands import parse_memory as parse_memory
from wgsextract_cli.core.alignment.samtools_commands import (
    regular_files_bytes as regular_files_bytes,
)
from wgsextract_cli.core.alignment.samtools_commands import sort_memory as sort_memory
from wgsextract_cli.core.atomic_output import atomic_output_mode as atomic_output_mode
from wgsextract_cli.core.atomic_output import (
    atomic_outputs_enabled as atomic_outputs_enabled,
)
from wgsextract_cli.core.atomic_output import safe_output as safe_output
from wgsextract_cli.core.chunked_alignment import Chunk as Chunk
from wgsextract_cli.core.chunked_alignment import ChunkedAlignment as ChunkedAlignment
from wgsextract_cli.core.command_messages.align import LOG_MESSAGES as LOG_MESSAGES
from wgsextract_cli.core.config import settings as settings
from wgsextract_cli.core.dependencies import get_tool_path as get_tool_path
from wgsextract_cli.core.dependency_checks import (
    log_dependency_info as log_dependency_info,
)
from wgsextract_cli.core.dependency_checks import (
    verify_dependencies as verify_dependencies,
)
from wgsextract_cli.core.genome_library import pair_stem as pair_stem
from wgsextract_cli.core.native_aligners import INSTALL_HINT as INSTALL_HINT
from wgsextract_cli.core.native_aligners import AlignerCommand as AlignerCommand
from wgsextract_cli.core.native_aligners import NativeAligner as NativeAligner
from wgsextract_cli.core.native_aligners import (
    NativeMemoryDecision as NativeMemoryDecision,
)
from wgsextract_cli.core.native_aligners import (
    find_native_aligner as find_native_aligner,
)
from wgsextract_cli.core.native_aligners import (
    native_gpu_preference as native_gpu_preference,
)
from wgsextract_cli.core.native_support import (
    require_native_tool as require_native_tool,
)
from wgsextract_cli.core.paths import absolute_path as absolute_path
from wgsextract_cli.core.paths import java_local_path as java_local_path
from wgsextract_cli.core.read_pair_inputs import validate_read_pair_inputs
from wgsextract_cli.core.ref_library.assets import is_fasta_path as is_fasta_path
from wgsextract_cli.core.ref_library.assets import (
    reference_genomes_dir as reference_genomes_dir,
)
from wgsextract_cli.core.ref_library.resolver import (
    ReferenceLibrary as ReferenceLibrary,
)
from wgsextract_cli.core.remote_input import is_url as is_url
from wgsextract_cli.core.resource_estimates import (
    estimate_resources as estimate_resources,
)
from wgsextract_cli.core.resource_estimates import (
    preflight_resources as preflight_resources,
)
from wgsextract_cli.core.resource_policy import stage_thread_plan as stage_thread_plan
from wgsextract_cli.core.results import current_result as current_result
from wgsextract_cli.core.results import warn as warn
from wgsextract_cli.core.staged_alignment import workspace_path as workspace_path
from wgsextract_cli.core.temp_directory import (
    configured_temp_directory as configured_temp_directory,
)
from wgsextract_cli.core.utils import UsageError as UsageError
from wgsextract_cli.core.utils import WGSExtractError as WGSExtractError
from wgsextract_cli.core.utils import get_resource_defaults as get_resource_defaults
from wgsextract_cli.core.utils import run_command as run_command
from wgsextract_cli.core.utils import run_pipeline as run_pipeline
from wgsextract_cli.core.variant_files import calculate_bam_md5 as calculate_bam_md5
from wgsextract_cli.core.variant_files import resolve_reference as resolve_reference
from wgsextract_cli.core.variant_files import verify_paths_exist as verify_paths_exist
from wgsextract_cli.core.warnings import indexed_read_count as indexed_read_count
from wgsextract_cli.core.warnings import (
    warn_alignment_sort_space as warn_alignment_sort_space,
)

if TYPE_CHECKING:
    pass


def _align_step_for_job(
    job: AlignJob,
    aligner: str,
    target: str | None,
    out_path: str,
) -> Any:
    from wgsextract_cli.commands.realignment.mapping import (
        _align_tools,
        reject_affected_mem2,
    )
    from wgsextract_cli.core.steps import Step

    reference = target if target and Path(target).is_file() else None
    inputs: dict[str, str | None] = {
        "fastq_r1": job.r1,
        "fastq_r2": job.r2,
        "reference": reference,
        "input_reference": job.input_ref,
    }
    return Step(
        "align",
        inputs=inputs,
        outputs=[out_path],
        params={
            "aligner": aligner,
            "platform": job.platform,
            "preset": job.preset,
            "long_read": bool(job.long_read),
            "format": job.format,
            **(
                {"output_profile": job.output_profile}
                if job.output_profile not in (None, "default")
                else {}
            ),
            "sample": job.sample,
            "gpu": bool(job.gpu),
            "ref": None if reference else job.ref,
            **({"fast": True} if job.fast else {}),
        },
        tools=_align_tools(aligner, job.platform, bool(job.gpu)),
        reject=reject_affected_mem2(job, aligner, target, inputs),
    )


def _resolve_align_target_ref(job: AlignJob) -> str | None:
    input_path = job.input or job.r1
    md5_sig = (
        calculate_bam_md5(input_path, None)
        if input_path and job.input and Path(input_path).is_file()
        else None
    )
    try:
        resolved = resolve_reference(
            job.ref, md5_sig, input_path if job.input else None
        )
    except Exception:
        return None
    return resolved if resolved and Path(resolved).is_file() else None


def run_align(
    params: ReadsAlignParams,
    *,
    explicit_read_pair: bool = False,
    saved_read_pair: bool = False,
) -> None:
    """The ``reads align`` operation (``api.reads.align``)."""
    from wgsextract_cli.commands.alignment.destination import alignment_destination

    validate_read_pair_inputs(params.COMMAND, params.r1, params.r2)
    if params.species != "human":
        from wgsextract_cli.commands.reads.pet import run_pet

        run_pet(
            params,
            explicit_read_pair=explicit_read_pair,
            saved_read_pair=saved_read_pair,
        )
        return
    add_read_inputs(params.r1, params.r2)
    job = AlignJob.of(params)
    job.explicit_read_pair = explicit_read_pair
    job.saved_read_pair = saved_read_pair
    for field in ("r1", "r2"):
        path = getattr(job, field)
        if path:
            setattr(job, field, str(Path(path).expanduser()))
    # Detecting the first read name would consume a one-shot stream.
    # Long-read streams need an explicit platform before choosing their tools.
    r1_is_file = bool(job.r1 and Path(job.r1).is_file())
    if job.r1 and not r1_is_file and not job.platform:
        job.platform = "illumina"

    if not r1_is_file:
        if params.dry_run:
            raise UsageError(
                "reads align --dry-run requires --r1 to be an existing file."
            )
        assert job.r1 is not None
        selected_aligner = select_aligner(job)
        verify_paths_exist(
            {
                label: path
                for label, path in (("--r1", job.r1), ("--r2", job.r2))
                if path and not is_url(path)
            }
        )
        outdir = job.outdir or str(absolute_path(job.r1).parent)
        Path(outdir).mkdir(parents=True, exist_ok=True)
        out_path = aligned_output_path(
            outdir,
            job.r1,
            job.r2,
            job.format,
            selected_aligner,
            explicit_read_pair=job.explicit_read_pair,
            saved_read_pair=job.saved_read_pair,
        )
        with (
            alignment_destination(
                out_path, {"fastq_r1": job.r1, "fastq_r2": job.r2}
            ) as destination,
            ExitStack() as cleanup,
            atomic_output_mode(True),
        ):
            destination.check()
            job.read_cleanup = cleanup
            run(job)
            destination.warn_unverified_publication()
        return

    from wgsextract_cli.commands.realignment.mapping import (
        _finish_alignment,
        _index_path,
        _index_step,
        _resume_alignment,
    )
    from wgsextract_cli.core.results import human_output
    from wgsextract_cli.core.steps import StepJournal, StepRun, resume_policy

    assert job.r1 is not None
    validate_output_profile(job.output_profile or "default")
    _cram_reference(job)
    job.platform = _alignment_file_platform(job) or resolve_platform(
        job.platform, job.r1, job.input_ref, job.r2
    )
    selected_aligner = select_aligner(job)
    if job.platform != "ultima":
        _refuse_unreadable_reads(job, selected_aligner)
        if not is_long_read(job) and selected_aligner != "pbmm2":
            _refuse_short_read_alignment_file(job)
    input_path = job.input or job.r1
    outdir = job.outdir or str(absolute_path(input_path).parent)
    out_path = aligned_output_path(
        outdir,
        job.r1,
        job.r2,
        job.format,
        selected_aligner,
        explicit_read_pair=job.explicit_read_pair,
        saved_read_pair=job.saved_read_pair,
    )
    target = _resolve_align_target_ref(job)
    if target:
        from wgsextract_cli.core.ref_library.assets import (
            refuse_unapproved_online_only_reference,
        )

        # Ownership verification now reads the reference before mapper setup.
        refuse_unapproved_online_only_reference(target)
    threads, memory = get_resource_defaults(job.threads, job.memory)
    policy = resume_policy(params)

    if params.dry_run:
        paths_to_check: dict[str, str] = {"--r1": job.r1}
        if job.r2:
            paths_to_check["--r2"] = job.r2
        verify_paths_exist(paths_to_check)

    if not params.dry_run:
        Path(outdir).mkdir(parents=True, exist_ok=True)

    align_step = _align_step_for_job(job, selected_aligner, target, out_path)
    with (
        alignment_destination(
            out_path, align_step.inputs, dry_run=params.dry_run
        ) as destination,
        StepJournal.for_output(out_path, "align", policy) as journal,
    ):
        align_decision = journal.check(align_step)
        destination.check(align_decision.record)
        align_decision = journal.decide(align_step)
        if not align_decision.run:
            _resume_alignment(journal, align_decision, out_path, target, threads)
            return
        if journal.dry_run:
            if not job.input:
                from wgsextract_cli.commands.alignment.preparation import (
                    _require_unambiguous_library,
                )

                _require_unambiguous_library(job.ref, "Alignment")
            if not target:
                from wgsextract_cli.core.ref_library.needs import (
                    missing_reference_error,
                )

                raise missing_reference_error(
                    "alignment",
                    input_path=input_path,
                    ref=job.ref,
                )
        if selected_aligner == "minimap2":
            plan_minimap2_index(job, target)
        if journal.dry_run:
            index_step = _index_step(out_path)
            journal.decide(index_step, after=[align_decision])
            plan: dict[str, object] = {
                "dry_run": True,
                "aligner": selected_aligner,
                "platform": job.platform,
                "r1": str(absolute_path(job.r1)),
                "r2": str(absolute_path(job.r2)) if job.r2 else None,
                "reference": target,
                "format": job.format,
                "output_profile": job.output_profile or "default",
                "threads": int(threads),
                "outputs": [out_path, _index_path(out_path)],
            }
            if (
                selected_aligner == "bwa"
                and not job.gpu
                and job.r2
                and target
                and Path(target + ".fai").is_file()
                and duplicate_marker(paired=True) == "samblaster"
            ):
                stats = fastq_input_statistics(job.r1, job.r2)
                filled = sort_memory(
                    threads,
                    memory,
                    input_bytes=regular_files_bytes([job.r1, job.r2]),
                    log=False,
                )
                command, sorting = short_read_command(
                    job,
                    target,
                    threads=threads,
                    memory=filled,
                    samblaster=True,
                    reads=stats.reads if stats else None,
                    read_length=stats.read_length if stats else None,
                    announce=False,
                )
                if command.engine == "bwa" and not command.gpu:
                    plan["bwa_sort_memory"] = sorting
            if selected_aligner == "minimap2" and not job.gpu and is_long_read(job):
                from wgsextract_cli.commands.realignment.resources import (
                    _minimap2_needs,
                )
                from wgsextract_cli.core.alignment.memory import (
                    minimap2_startup_seconds,
                )

                seconds = minimap2_startup_seconds(
                    target, _minimap2_preset(job), job.saved_index is not None
                )
                plan["minimap2_startup_seconds"] = seconds
                needs = _minimap2_needs(job, [job.r1], target, threads, memory)
                plan["minimap2_memory_bytes"] = needs.memory
            if job.saved_index:
                plan["minimap2_index"] = job.saved_index.parameters()

            current_result().set_details(plan)
            human_output(f"Dry run: reads align ({selected_aligner}, {job.platform})")
            if job.saved_index:
                human_output(f"  Saved minimap2 index: {job.saved_index.path}")
            if "minimap2_startup_seconds" in plan:
                human_output(
                    f"  Estimated minimap2 index startup: {seconds:.1f} seconds."
                )
                if needs.memory is not None:
                    human_output(
                        f"  Estimated CPU alignment RAM: {needs.memory / 1024**3:.2f} GiB."
                    )
            if "bwa_sort_memory" in plan:
                human_output(f"  Sort memory per thread: {plan['bwa_sort_memory']}")
            human_output(f"  Read 1:    {plan['r1']}")
            if plan["r2"]:
                human_output(f"  Read 2:    {plan['r2']}")
            human_output(f"  Reference: {target}")
            human_output(f"  Output:    {out_path}")
            human_output(f"  Index:     {_index_path(out_path)}")
            return

        aligning: StepRun | None = None

        def before_write() -> None:
            nonlocal aligning
            destination.warn_replacement()
            aligning = journal.start(align_decision, preserve_published=True)

        job.before_replace = destination.before_replace
        job.finalize = destination.finalize
        with ExitStack() as cleanup, atomic_output_mode(True):
            job.read_cleanup = cleanup
            run(job, before_write=before_write)
        ownership_verified = destination.ownership_verified
        if not ownership_verified:
            destination.warn_unverified_publication()

        if ownership_verified and aligning is not None and Path(out_path).is_file():
            if Path(_index_path(out_path)).is_file():
                _finish_alignment(journal, aligning)
            else:
                journal.finish(aligning)


def add_read_inputs(r1: Path | None, r2: Path | None) -> None:
    """Record the reads that exist, as dispatch does for CLI arguments."""
    result = current_result()
    for path, role in ((r1, "fastq_r1"), (r2, "fastq_r2")):
        if path and path.expanduser().exists():
            result.add_input(path, role)


def run(job: AlignJob, *, before_write: Callable[[], None] | None = None) -> None:
    _cram_reference(job)
    job.platform = _alignment_file_platform(job) or resolve_platform(
        job.platform, job.r1, job.input_ref, job.r2
    )
    aligner = select_aligner(job)
    if job.platform == "ultima":
        align_ultima(job, job.input_cram_opt, before_write=before_write)
        return
    _refuse_unreadable_reads(job, aligner)
    # pbmm2 reads a PacBio BAM itself, whatever platform was resolved.
    if not is_long_read(job) and aligner != "pbmm2":
        _refuse_short_read_alignment_file(job)
    if job.gpu:
        if before_write is not None:
            before_write()
        _run_gpu(job, aligner)
        return
    if aligner == "pbmm2":
        if before_write is not None:
            before_write()
        align_pbmm2(job)
    elif aligner == "minimap2":
        align_minimap2(job, before_write=before_write)
    elif aligner == "bonefish":
        from wgsextract_cli.commands.alignment.bonefish import (
            align_bonefish,
            record_bonefish_certification,
        )

        record_bonefish_certification()
        align_bonefish(job, before_write=before_write)
    else:
        align_bwa(job, before_write=before_write)


def warn_bwa_mem3_fast(binary: str) -> None:
    warn(
        "bwa_mem3_fast",
        f"Aligned with {binary} --fast: bwa-mem3's speed preset trades "
        "alignments for speed, so this output differs from BWA's. Drop --fast "
        "for BWA's exact alignments.",
        aligner=binary,
    )


def align_bwa(
    job: AlignJob,
    *,
    upstream: Sequence[Sequence[object]] = (),
    discarded_fastq: Path | None = None,
    read_paths: list[str] | None = None,
    additional_ram_bytes: int = 0,
    before_write: Callable[[], None] | None = None,
) -> None:
    """BWA-MEM alignment with bwa or bwa-mem2 (short_read_aligner's choice),
    or bwa-mem3."""
    setup, aligner = _bwa_setup(
        job,
        "BWA alignment",
        read_paths=read_paths,
        additional_ram_bytes=additional_ram_bytes,
    )

    out_bam = setup.output_path(job.format)
    if job.staging_disk_short and not aligner.gpu:
        from wgsextract_cli.core.staged_alignment import discard_partial_mapping

        discard_partial_mapping(workspace_path(out_bam))

    logging.info(
        LOG_MESSAGES["aligning_reads"].format(
            input=read_paths[0] if read_paths else job.r1,
            output=out_bam,
            tool=aligner.binary,
        )
    )
    tool = aligner.tool
    aligner.record()
    if aligner.bwa_mem3_mode == "fast":
        warn_bwa_mem3_fast(aligner.binary)
    align_cmd = [
        *aligner.mem_argv(), "-K", BWA_BATCH_BASES, "-t", setup.alignment_threads or setup.threads,
        "-R", read_group(setup.read_group_stem, job.sample, job.platform),
    ]  # fmt: skip
    ref = Path(setup.ref)
    try:
        command = (
            [*align_cmd, "-p", ref, "-"]
            if upstream
            else [*align_cmd, ref, Path(setup.r1), *([Path(job.r2)] if job.r2 else [])]
        )
        run_streamed_alignment(
            command,
            out_bam,
            threads=setup.threads,
            memory=setup.sort_budget,
            fmt=job.format,
            output_profile=job.output_profile or "default",
            ref=setup.ref,
            duplicates=duplicate_marker(paired=bool(job.r2)),
            upstream=list(upstream) if upstream else None,
            discarded_fastq=discarded_fastq,
            before_write=before_write,
            before_replace=job.before_replace,
            finalize=job.finalize,
            expected_reads=job.read_count,
            exact_reads=job.exact_reads,
            input_bytes=regular_files_bytes(
                read_paths or [p for p in (setup.r1, job.r2) if p]
            ),
            staged_mode=aligner.staged,
            compression_threads=setup.compression_threads,
            retire_fastqs=job.retire_fastqs,
            read_length=job.input_reads.read_length if job.input_reads else None,
            dense_sa=aligner.dense_sa,
            index_suffixes=bwa_index_suffixes(aligner.memory_model)
            if aligner.staged
            else (),
            sort_total_threads=job.sort_threads is not None,
        )
    except (OSError, subprocess.SubprocessError, WGSExtractError) as e:
        raise WGSExtractError(f"{aligner.binary} alignment failed: {e}") from e
    record_alignment(out_bam, tool, setup.ref)

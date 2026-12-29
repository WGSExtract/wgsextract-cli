"""Alignment short reads helpers."""

from __future__ import annotations

# PEP 810 (Python 3.15+): defer backend imports at their actual use sites.
__lazy_modules__ = [
    "psutil",
    "wgsextract_cli.core.bwa_mem2",
    "wgsextract_cli.core.dense_suffix_array",
]

import logging
import subprocess
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

import psutil

import wgsextract_cli.core.bwa_mem2 as bwa_mem2
import wgsextract_cli.core.dense_suffix_array as dense_suffix_array
from wgsextract_cli.core.alignment import bwa_index
from wgsextract_cli.core.alignment.memory import (
    BWA_MEM3_CUDA_BYTES,
    BWA_MEM3_METAL_BYTES,
    MINIMAP2_CUDA_BYTES,
    CommitCheck,
    WindowsCommitLimits,
    available_memory,
    bwa_gpu_memory,
    estimate_mapping_memory,
    windows_commit_limits,
)
from wgsextract_cli.core.alignment.samtools_commands import (
    parse_memory,
    samtools_sort_consolidates,
)
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.native_aligners import (
    BWA_MEM3_COMPAT,
    BWA_MEM3_FAST,
    INSTALL_HINT,
    AlignerCommand,
    NativeAligner,
    NativeAlignerUnusable,
    NativeMemoryDecision,
    build_path,
    bwa_mem3_failure,
    find_bwa_mem3,
    find_compact_mem3,
    find_native_aligner,
    installed_build,
    native_gpu_preference,
    native_setting,
    on_linux,
    on_windows_x64,
    platform_binaries,
    windows_mem3,
)
from wgsextract_cli.core.pixi_tools import pixi_install_command
from wgsextract_cli.core.resource_estimates import PreflightEstimate
from wgsextract_cli.core.resource_policy import stage_thread_plan
from wgsextract_cli.core.result_warnings import ResultWarning
from wgsextract_cli.core.results import current_result
from wgsextract_cli.core.utils import (
    UsageError,
    WGSExtractError,
)

from .selection import (
    requested_aligner,
)

if TYPE_CHECKING:
    pass

from .common import (
    AlignJob,
    StreamingMemoryUnavailable,
    ensure_fasta_index,
)


def short_read_aligner(
    requested: str,
    ref: str,
    *,
    threads: str = "1",
    alignment_threads: str | None = None,
    memory: str = "512M",
    samblaster: bool = True,
    reads: int | None = None,
    native_aligners: str | None = "off",
) -> str:
    """bwa or bwa-mem2 for --aligner bwa, bwa-mem2 or auto. Auto takes bwa-mem2,
    which is faster than bwa but writes different records, when it will run
    (upstream bwa-mem2, or with ``native_aligners`` wgse-bwa-mem2 0.5.0 and
    later, which needs no upstream bwa-mem2) and the reference has the index
    it reads that fits in this computer's memory (that build's estimate leaves
    out the .0123 file; AlignerCommand.memory_model)."""
    if requested != "auto":
        return requested
    model = bwa_mem2_memory_model(native_aligners)
    if model == "bwa-mem2" and get_tool_path("bwa-mem2") is None:
        return "bwa"
    memory = short_read_sort_memory("bwa-mem2", memory, log=False)
    needed = estimate_mapping_memory(
        ref,
        model,
        threads=threads,
        alignment_threads=alignment_threads,
        memory=memory,
        samblaster=samblaster,
        reads=reads,
    ).total
    fits = available_memory() >= needed
    if bwa_mem2_index_ready(model, ref):
        if fits:
            if model == "wgse-bwa-mem2":
                logging.info(
                    "Auto chose bwa-mem2 (records differ from bwa's): "
                    "wgse-bwa-mem2 0.5.0 or later maps without the .0123 file "
                    f"and fits in {needed / 1024**3:.1f} GiB. Use --aligner bwa "
                    "to keep bwa's records."
                )
            return "bwa-mem2"
        logging.info(
            f"Not using {model}: the alignment pipeline needs about "
            f"{needed / 1024**3:.1f} GiB of available RAM. Use --aligner bwa "
            "or lower --memory."
        )
    elif fits and find_native_aligner("bwa", native_aligners, probe=True) is None:
        # wgse-bwa is about as fast or faster, and keeps bwa's records.
        logging.info(
            "bwa-mem2 would align this about a third faster; "
            f"`wgsextract ref index --aligner bwa-mem2 --ref {ref}` sets it up."
        )
    return "bwa"


def _automatic_sort_memory(job: AlignJob) -> bool:
    requested = job.memory if job.memory_explicit else settings.get("memory_limit")
    return requested is None or str(requested).strip().lower() == "auto"


class DiskFallback(NamedTuple):
    command: AlignerCommand
    sorting: str
    estimate: PreflightEstimate


def disk_fallback(
    job: AlignJob,
    staged: PreflightEstimate,
    workspace: Path,
    cpu_estimate: Callable[[], DiskFallback | None],
    *,
    ram_required: bool = True,
) -> DiskFallback | None:
    """Keep the guarded plan unless a fresh direct run fits on every volume and in RAM.
    Without ``ram_required`` (staged compact bwa-mem3), low RAM only warns, as it
    does for direct bwa when compact isn't installed."""
    if job.staging_disk_short or not any(
        row.resource == "disk" and row.status == "LOW" for row in staged.resources
    ):
        return None
    if requested_aligner(job) == "bwa-mem3":
        return None  # An explicit request doesn't change to bwa.
    # Leave checkpoint validation to the staged worker. Never bypass it
    # (including its refusal of stale or incomplete work) to save disk.
    if any((workspace / name).exists() for name in ("alignment.json", "parts.json")):
        return None
    try:
        cpu = cpu_estimate()
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if cpu is None or cpu.command.gpu:
        return None
    rows = [r for r in cpu.estimate.resources if r.resource in {"disk", "memory"}]
    if {r.resource for r in rows} != {"disk", "memory"} or any(
        r.status != "OK" for r in rows if ram_required or r.resource == "disk"
    ):
        return None
    job.staging_disk_short = True
    logging.info(
        "Not enough disk space for staged alignment. The direct CPU plan fits%s.",
        "" if ram_required else " on disk",
    )
    return cpu


def short_read_command(
    job: AlignJob,
    ref: str,
    *,
    threads: str,
    memory: str,
    samblaster: bool,
    reads: int | None,
    read_length: float | None,
    additional_ram_bytes: int = 0,
    announce: bool = True,
    deferred_mem3_notes: list[ResultWarning] | None = None,
) -> tuple[AlignerCommand, str]:
    """How to run --aligner bwa, bwa-mem2 or auto (short_read_aligner's choice,
    or an Apple Silicon build in its place; native_short_read_aligner), and
    the sort memory per thread to use. Without ``announce``, a plan made
    before the alignment (realign's) logs less."""
    requested = requested_aligner(job)
    if job.staging_disk_short or (requested == "auto" and job.compact_checkpoint):
        requested = "bwa"
    tool = short_read_aligner(
        requested,
        ref,
        threads=threads,
        alignment_threads=str(stage_thread_plan(job.threads).alignment),
        memory=memory,
        samblaster=samblaster,
        reads=reads,
        native_aligners=job.native_aligners,
    )
    if tool == "bwa-mem2":
        ensure_fasta_index(ref)
    aligner, sorting = native_short_read_aligner(
        job,
        tool,
        ref,
        threads=threads,
        memory=short_read_sort_memory(tool, memory, log=announce),
        samblaster=samblaster,
        reads=reads,
        read_length=read_length,
        additional_ram_bytes=additional_ram_bytes,
        announce=announce,
        deferred_mem3_notes=deferred_mem3_notes,
    )
    # Only change the downstream sort. Realignment's collate budget determines
    # the order of the pairs that reach BWA, and hence their alignments.
    # Keep the existing streaming fit check: if collation does not fit beside
    # alignment, realign extracts first and sizes the downstream sort then.
    if (
        aligner.engine != "bwa"
        or aligner.gpu
        or not samblaster
        or additional_ram_bytes
        or not _automatic_sort_memory(job)
    ):
        return aligner, sorting
    amount, unit = parse_memory(sorting)
    mib = amount * (1024 if unit == "G" else 1)
    if mib <= 64:
        return aligner, sorting
    estimate = estimate_mapping_memory(
        ref,
        "bwa",
        threads=threads,
        alignment_threads=str(
            job.alignment_threads or stage_thread_plan(job.threads).alignment
        ),
        memory=sorting,
        reads=reads,
        read_length=read_length,
        platform=job.platform,
        dense_sa_bytes=aligner.dense_sa_bytes,
    )
    available = available_memory()
    remaining = available - (estimate.total - estimate.sort)
    # Older samtools needs a file descriptor per spill. A smaller budget can
    # make a previously feasible sort fail after FASTQ extraction.
    if remaining >= estimate.sort or not samtools_sort_consolidates():
        return aligner, sorting
    # Sort memory scales linearly with -m. Keep the largest fitting step;
    # even when BWA alone is too large, leave its existing LOW warning intact.
    chosen = 64
    for step in (4096, 2048, 1024, *_GPU_SORT_MEMORY_STEPS_MIB, 128):
        if step < mib and estimate.sort * step <= remaining * mib:
            chosen = step
            break
    reduced = f"{chosen}M"
    if aligner.memory_decision:
        aligner = replace(
            aligner,
            memory_decision=replace(
                aligner.memory_decision, sort_memory_actual=reduced
            ),
        )
    if announce:
        logging.info(
            "With %.1f GiB available, reducing BWA sort memory from %s to %s per thread. "
            "Sorting may take longer and use more temporary files.",
            available / 1024**3,
            sorting,
            reduced,
        )
        current_result().provenance.params["bwa_sort_memory"] = reduced
    return aligner, reduced


def stand_in_label(aligner: AlignerCommand) -> str | None:
    """How memory checks name a build running in another aligner's place."""
    if aligner.engine == aligner.tool:
        return None
    return f"{aligner.binary} (in place of {aligner.tool})"


def streaming_mapping_fits(
    ref: str,
    tool: str,
    *,
    threads: str,
    alignment_threads: str | None = None,
    memory: str,
    samblaster: bool,
    reads: int | None,
    platform: str | None,
    read_length: float | None,
    additional_ram_bytes: int,
    preset: str | None = None,
    saved_index: bool = False,
    small_ont_batch: bool = False,
    gpu_bytes: int = 0,
    dense_sa_bytes: int = 0,
    staged: bool = False,
) -> bool:
    estimate = estimate_mapping_memory(
        ref,
        tool,
        threads=threads,
        alignment_threads=alignment_threads,
        memory=short_read_sort_memory(tool, memory, log=False),
        samblaster=samblaster,
        reads=reads,
        platform=platform,
        read_length=read_length,
        preset=preset,
        saved_index=saved_index,
        small_ont_batch=small_ont_batch,
        gpu_bytes=gpu_bytes,
        dense_sa_bytes=dense_sa_bytes,
        staged=staged,
    )
    if estimate.total + additional_ram_bytes > available_memory():
        return False
    if gpu_bytes and tool == "bwa" and not staged and on_windows_x64():
        need = estimate.bwa_commit(gpu_bytes, additional_ram_bytes)
        return not windows_commit_limits().budget(need).short
    return True


def short_read_sort_memory(aligner: str, memory: str, *, log: bool = True) -> str:
    """Keep more memory for MEM2's index without exceeding the user's budget."""
    if aligner != "bwa-mem2":
        return memory
    amount, unit = parse_memory(memory)
    if amount * (1024 if unit == "G" else 1) > 256:
        if log:
            logging.info(
                f"Capping bwa-mem2 sort memory at 256M per thread (budget {memory})."
            )
        return "256M"
    return memory


# Memory left for the OS and other applications when wgse-bwa's GPU backend
# (Metal or CUDA) must fit.
_GPU_HEADROOM_BYTES = 2 * 1024**3
_GPU_SORT_MEMORY_STEPS_MIB = (768, 512, 384, 256)


def native_short_read_aligner(
    job: AlignJob,
    tool: str,
    ref: str,
    *,
    threads: str,
    memory: str,
    samblaster: bool,
    reads: int | None,
    read_length: float | None,
    additional_ram_bytes: int = 0,
    announce: bool = True,
    deferred_mem3_notes: list[ResultWarning] | None = None,
) -> tuple[AlignerCommand, str]:
    """How to run bwa or bwa-mem2, and the sort memory per thread to use.

    Its build (wgse-bwa, wgse-bwa-mem2) writes the same alignments; it runs on
    its GPU (Metal on Apple Silicon, CUDA on Linux or Windows) when it can. wgse-bwa's GPU
    backend needs bwa_gpu_memory more RAM: when the pipeline's estimate with it
    exceeds physical RAM less headroom or the RAM available now, sort memory
    is lowered without changing the output. When even 256M doesn't fit,
    wgse-bwa runs on the CPU, whose buffers are not wired for GPU access.
    An over-budget CPU fallback also caps sort memory at 256M per thread.
    Workers and the scientific batch size are unchanged. Streaming realign
    counts additional_ram_bytes beside the same pipeline.
    wgse-bwa-mem2 keeps bwa-mem2's (CPU) estimate, which also covers its CPU
    fallback when the GPU can't hold its index tables; from 0.5.0 that
    estimate leaves out the .0123 file it no longer loads
    (AlignerCommand.memory_model).
    bwa-mem3 (wgse-bwa-mem3 on Apple Silicon, Bioconda's on Linux) writes
    either's exact records faster, so it runs in their place when it fits
    (bwa_mem3_stand_in). Linux auto falls back to wgse-bwa when MEM3 cannot fit.
    Saved compact MEM3 work keeps its original aligner.
    wgse-bwa reads the reference's dense suffix-array file only when the run
    asks (job.dense_suffix_array, dense_suffix_array.for_alignment); it
    counts as index memory.
    """

    stand_in = bwa_mem3_stand_in(
        job,
        tool,
        ref,
        threads=threads,
        memory=memory,
        samblaster=samblaster,
        reads=reads,
        read_length=read_length,
        additional_ram_bytes=additional_ram_bytes,
        announce=announce,
        deferred_mem3_notes=deferred_mem3_notes,
    )
    dense = bool(job.dense_suffix_array)
    if stand_in is not None:
        if announce:
            dense_suffix_array.other_aligner(stand_in.binary, enabled=dense)
            if not stand_in.staged:
                stand_in.announce()
        return stand_in, stand_in.sort_memory(memory)
    native = find_native_aligner(tool, job.native_aligners)
    if tool != "bwa":
        if announce:
            aligner_name = native.binary if native else tool
            dense_suffix_array.other_aligner(aligner_name, enabled=dense)
        dense = False
    dense_sa = dense_suffix_array.for_alignment(native, ref, enabled=dense)
    if native is None:
        return AlignerCommand(tool), memory
    if native.gpu is None:
        aligner = AlignerCommand(tool, native, dense_sa=dense_sa)
    elif tool != "bwa":
        aligner = AlignerCommand(tool, native, gpu=True)
    elif (
        native.gpu == "cuda"
        and on_windows_x64()
        and native_gpu_preference(job.prefer_native_gpu) is False
    ):
        if announce:
            logging.info(
                "Using wgse-bwa on the CPU: CUDA was disabled by "
                "--no-prefer-native-gpu or config prefer_native_gpu=false."
            )
        aligner = AlignerCommand(tool, native, dense_sa=dense_sa)
    else:
        aligner, memory = _bwa_gpu_fit(
            job,
            native,
            ref,
            threads=threads,
            memory=memory,
            samblaster=samblaster,
            reads=reads,
            read_length=read_length,
            additional_ram_bytes=additional_ram_bytes,
            dense_sa=dense_sa,
        )
    if announce and not aligner.staged:
        aligner.announce()
    return aligner, memory


def _bwa_gpu_fit(
    job: AlignJob,
    native: NativeAligner,
    ref: str,
    *,
    threads: str,
    memory: str,
    samblaster: bool,
    reads: int | None,
    read_length: float | None,
    additional_ram_bytes: int,
    dense_sa: Path | None,
) -> tuple[AlignerCommand, str]:
    """wgse-bwa on its GPU with the sort memory per thread that lets it fit
    (see native_short_read_aligner), else on the CPU with bounded sort memory."""
    tool = "bwa"
    gpu = bwa_gpu_memory(ref, reads, dense_sa_file=dense_sa is not None)
    dense_sa_bytes = dense_sa.stat().st_size if dense_sa else 0
    budget = _gpu_budget(additional_ram_bytes)
    windows_cuda = native.gpu == "cuda" and on_windows_x64()
    limits = windows_commit_limits() if windows_cuda else WindowsCommitLimits(None)
    amount, unit = parse_memory(memory)
    mib = amount * (1024 if unit == "G" else 1)
    candidates = [memory] + [
        f"{step}M" for step in _GPU_SORT_MEMORY_STEPS_MIB if step < mib
    ]

    def needed(sort_memory: str, gpu_bytes: int = gpu) -> tuple[int, CommitCheck]:
        estimate = estimate_mapping_memory(
            ref,
            tool,
            threads=threads,
            alignment_threads=str(
                stage_thread_plan(job.threads, metal=bool(gpu_bytes)).alignment
            ),
            memory=sort_memory,
            samblaster=samblaster,
            reads=reads,
            platform=job.platform,
            read_length=read_length,
            gpu_bytes=gpu_bytes,
            dense_sa_bytes=dense_sa_bytes,
        )
        physical = estimate.total + additional_ram_bytes
        return physical, limits.budget(
            estimate.bwa_commit(gpu_bytes, additional_ram_bytes)
        )

    ram_fitting = fitting = None
    for candidate in candidates:
        physical, committed = needed(candidate)
        if physical > budget:
            continue
        if ram_fitting is None:
            ram_fitting = candidate
        if not windows_cuda or (limits.system is not None and not committed.short):
            fitting = candidate
            break
    preferred_memory = memory if job.memory_explicit or mib <= 256 else "256M"
    if (
        fitting is None
        and not windows_cuda
        and native_gpu_preference(job.prefer_native_gpu)
    ):
        logging.info(
            "Preferring %s's native GPU (--prefer-native-gpu): estimated %.1f GiB "
            "against a %.1f GiB memory budget after GPU sort step-down; using %s. "
            "This speed preference may cause heavy swapping.",
            native.binary,
            needed(preferred_memory)[0] / 1024**3,
            budget / 1024**3,
            preferred_memory,
        )
        return AlignerCommand(
            tool,
            native,
            gpu=True,
            dense_sa=dense_sa,
            memory_decision=NativeMemoryDecision(
                "prefer_gpu",
                needed(preferred_memory)[0],
                budget,
                memory,
                preferred_memory,
            ),
        ), preferred_memory

    if fitting is None:
        requested_memory = memory
        gpu_estimate, gpu_commit = needed(candidates[-1])
        staged_estimate = None
        if native.gpu == "metal" and samblaster and not job.staging_disk_short:
            chunk_memory = memory
            for chunk_memory in _staged_sort_memories(job, memory):
                staged_estimate = (
                    estimate_mapping_memory(
                        ref,
                        tool,
                        threads=threads,
                        alignment_threads=str(
                            stage_thread_plan(job.threads, metal=True).alignment
                        ),
                        memory=chunk_memory,
                        samblaster=True,
                        reads=reads,
                        platform=job.platform,
                        read_length=read_length,
                        gpu_bytes=gpu,
                        dense_sa_bytes=dense_sa_bytes,
                        staged=True,
                    ).total
                    + additional_ram_bytes
                )
                if staged_estimate <= budget:
                    break
            assert staged_estimate is not None
            if staged_estimate <= budget:
                return AlignerCommand(
                    tool,
                    native,
                    gpu=True,
                    dense_sa=dense_sa,
                    staged=True,
                    memory_decision=NativeMemoryDecision(
                        "memory_budget_metal_staged",
                        staged_estimate,
                        budget,
                        memory,
                        chunk_memory,
                        staged_estimate,
                    ),
                ), chunk_memory
        reason = "memory_budget_cpu"
        limit = budget
        if job.staging_disk_short and native.gpu == "metal":
            reason = "disk_budget_cpu"
        elif windows_cuda and limits.system is None:
            reason = "windows_commit_unavailable_cpu"
            logging.info(
                "Running %s on the CPU because the memory limit set by Windows or "
                "the program that started WGS Extract could not be checked. "
                "To use the graphics card (CUDA), check the launcher's memory limit.",
                native.binary,
            )
        elif gpu_commit.short:
            reason = "windows_commit_budget_cpu"
            assert gpu_commit.available is not None
            gpu_estimate, limit = gpu_commit.needed, gpu_commit.available
            logging.info(
                "Running %s on the CPU: using the graphics card (CUDA) needs "
                "about %.1f GiB, but Windows or the program that started WGS Extract "
                "allows only %.1f GiB to be reserved (Windows commit). "
                "To use CUDA, close other programs, increase the Windows page file "
                "or raise the launcher's memory limit. Alignment records are unchanged.",
                native.binary,
                gpu_estimate / 1024**3,
                limit / 1024**3,
            )
        else:
            override = (
                ""
                if windows_cuda
                else " Use --prefer-native-gpu (config prefer_native_gpu=true) "
                "to favor speed instead, accepting possible heavy swapping."
            )
            logging.info(
                "Running %s on the CPU: with its %s GPU backend the alignment "
                "is estimated to need %.1f GiB, more than the %.1f GiB memory budget.%s",
                native.binary,
                _gpu_name(native),
                gpu_estimate / 1024**3,
                budget / 1024**3,
                override,
            )
        cpu_ram, cpu_commit = needed(memory, 0)
        if mib > 256 and (cpu_ram > budget or cpu_commit.short):
            if not job.staging_disk_short:
                logging.info(
                    "Sorting with 256M per thread (not %s) to reduce the over-budget "
                    "CPU pipeline's concurrent memory; workers and batch size are unchanged.",
                    memory,
                )
            memory = "256M"
        aligner = AlignerCommand(
            tool,
            native,
            dense_sa=dense_sa,
            memory_decision=NativeMemoryDecision(
                reason,
                gpu_estimate,
                limit,
                requested_memory,
                memory,
                staged_estimate,
            ),
        )
    else:
        commit_limited = fitting != ram_fitting
        if fitting != memory:
            logging.info(
                f"Sorting with {fitting} per thread (not {memory}) to leave "
                f"{'Windows commit ' if commit_limited else ''}room for "
                f"{native.binary}'s {_gpu_name(native)} GPU backend; the output "
                "is the same."
            )
        decision = (
            NativeMemoryDecision(
                "windows_commit_budget_low_sort"
                if commit_limited
                else f"memory_budget_{native.gpu}_low_sort",
                committed.needed if commit_limited else physical,
                committed.available
                if commit_limited and committed.available is not None
                else budget,
                memory,
                fitting,
            )
            if fitting != memory
            else None
        )
        aligner = AlignerCommand(
            tool, native, gpu=True, dense_sa=dense_sa, memory_decision=decision
        )
        memory = fitting
    return aligner, memory


def _staged_sort_memories(job: AlignJob, memory: str) -> list[str]:
    """Sort memory per thread to try for staged alignment, largest first."""
    amount, unit = parse_memory("2G" if _automatic_sort_memory(job) else memory)
    mib = amount * (1024 if unit == "G" else 1)
    first = "2G" if mib >= 2048 else memory
    return [first] + [f"{step}M" for step in (1024, 512, 256) if step < min(mib, 2048)]


def _gpu_name(native: NativeAligner) -> str:
    return "CUDA" if native.gpu == "cuda" else "Metal"


def _gpu_budget(additional_ram_bytes: int) -> int:
    """The RAM an aligner's GPU backend may count on: this machine's less
    headroom, and for streaming realign (additional_ram_bytes) no more than is
    available now."""
    budget = psutil.virtual_memory().total - _GPU_HEADROOM_BYTES
    if additional_ram_bytes:
        budget = min(budget, available_memory())
    return int(budget)


def bwa_mem3_build(job: AlignJob, tool: str, ref: str) -> NativeAligner | None:
    """The bwa-mem3 (wgse-bwa-mem3 on Windows, Apple Silicon and Linux x86-64, else
    Bioconda's on Linux: find_bwa_mem3) that can write ``tool``'s exact
    records (--compat) for this run, memory aside, or None. It needs the reference's bwa-mem2 index.
    For bwa-mem2's records it must also have the reference-start fix (#3067).
    Ultima reads keep BWA, which is qualified for their flow tags."""
    if (
        job.staging_disk_short
        or tool not in BWA_MEM3_COMPAT
        or job.platform == "ultima"
    ):
        return None
    if not bwa_mem2.has_bwa_mem3_index(ref):
        return None
    native = find_bwa_mem3(job.native_aligners, instead=tool)
    if tool == "bwa-mem2" and native is not None and not native.fixes_mem2_start:
        logging.info(
            f"Not using {native.binary} {native.version} in place of bwa-mem2: it "
            "can misplace reads near the start of the first reference sequence. "
            "wgse-bwa-mem3 0.4.2 fixes this."
        )
        return None
    if (
        native is None
        and tool == "bwa"
        and not (
            on_linux()
            and requested_aligner(job) == "auto"
            and not job.compact_checkpoint
        )
    ):
        return find_compact_mem3(job.native_aligners)
    return native


def bwa_mem3_stand_in(
    job: AlignJob,
    tool: str,
    ref: str,
    *,
    threads: str,
    memory: str,
    samblaster: bool,
    reads: int | None,
    read_length: float | None,
    additional_ram_bytes: int = 0,
    announce: bool = True,
    deferred_mem3_notes: list[ResultWarning] | None = None,
) -> AlignerCommand | None:
    """bwa-mem3 writing bwa's or bwa-mem2's exact records (--compat) in
    place of ``tool`` (bwa_mem3_build), or None when its pipeline won't fit.

    In bwa's place it needs more memory than bwa, so its estimate must fit
    the RAM available now; otherwise (on small Macs) wgse-bwa or bwa aligns.
    In bwa-mem2's place it is taken when it needs no more than the bwa-mem2
    that would run instead (wgse-bwa-mem2 0.5.0 and later without the .0123
    file), or fits this Mac's RAM less headroom (as wgse-bwa's GPU backend must);
    an explicit --aligner bwa-mem2 then still stops when it doesn't fit the
    RAM available (_bwa_setup's check_mapping_memory). When auto chose
    bwa-mem2 it must fit the RAM available, as auto's choice did."""
    native = bwa_mem3_build(job, tool, ref)
    if native is None:
        return None
    aligner = AlignerCommand(
        tool,
        native,
        gpu=native.gpu is not None,
        options=(f"--compat={BWA_MEM3_COMPAT[tool]}",),
    )

    return fit_mem3(
        job,
        aligner,
        ref,
        threads=threads,
        memory=memory,
        samblaster=samblaster,
        reads=reads,
        read_length=read_length,
        additional_ram_bytes=additional_ram_bytes,
        announce=announce,
        deferred_mem3_notes=deferred_mem3_notes,
    )


def report_mem3_memory_note(note: ResultWarning) -> None:
    logging.info(note.message)
    current_result().warn(note.code, note.message, **note.details)


def fit_mem3(
    job: AlignJob,
    aligner: AlignerCommand,
    ref: str,
    *,
    threads: str,
    memory: str,
    samblaster: bool,
    reads: int | None,
    read_length: float | None,
    additional_ram_bytes: int,
    announce: bool = True,
    deferred_mem3_notes: list[ResultWarning] | None = None,
) -> AlignerCommand | None:
    """Keep stock when it fits; compact only implements BWA-compatible output."""
    tool = aligner.tool
    explicit = tool == "bwa-mem3"
    compact_only = aligner.memory_model == "bwa-mem3-compact"
    compat_bwa = aligner.bwa_mem3_mode == "compat=bwa-mem"
    can_stage = samblaster and not job.staging_disk_short and not windows_mem3()

    def needed(
        engine: str, gpu_bytes: int = 0, *, sort: str = memory, staged: bool = False
    ) -> int:
        estimate = estimate_mapping_memory(
            ref,
            engine,
            threads=threads,
            alignment_threads=str(
                stage_thread_plan(job.threads, metal=bool(gpu_bytes)).alignment
            ),
            memory=sort,
            samblaster=samblaster,
            reads=reads,
            platform=job.platform,
            read_length=read_length,
            gpu_bytes=gpu_bytes,
            staged=staged,
        )
        return estimate.total + additional_ram_bytes

    def staged_plan(compact: NativeAligner, sort: str, size: int) -> AlignerCommand:
        return AlignerCommand(
            tool,
            compact,
            options=aligner.options,
            staged=True,
            memory_decision=NativeMemoryDecision(
                "memory_budget_compact_staged", size, limit, memory, sort, size
            ),
        )

    stand_in = needed("bwa-mem3", aligner_gpu_bytes(aligner, ref, reads))
    budget = _gpu_budget(additional_ram_bytes)
    if tool == "bwa" or explicit:
        limit = min(budget, available_memory())
        room = f"the {limit / 1024**3:.1f} GiB of RAM available"
    elif requested_aligner(job) == "auto":
        # Auto chose bwa-mem2 because it fits the RAM available now.
        limit = available_memory()
        room = f"the {limit / 1024**3:.1f} GiB of RAM available"
    else:
        limit = max(budget, needed(bwa_mem2_memory_model(job.native_aligners)))
        room = f"the {budget / 1024**3:.1f} GiB of RAM it can use"
    if can_stage and compat_bwa and job.compact_checkpoint:
        saved = (
            aligner.native if compact_only else find_compact_mem3(job.native_aligners)
        )
        if saved is not None:
            if additional_ram_bytes:
                raise StreamingMemoryUnavailable(
                    "Resuming saved compact bwa-mem3 work needs extracted FASTQs"
                )
            sort = job.compact_checkpoint
            size = needed("bwa-mem3-compact", sort=sort, staged=True)
            return staged_plan(saved, sort, size)
    if on_linux() and requested_aligner(job) == "auto" and not job.compact_checkpoint:
        # A new automatic run uses BWA rather than compact MEM3 under memory
        # pressure. Saved compact work above retains its original execution plan.
        if not compact_only:
            if stand_in <= limit:
                return aligner
            cpu_needed = needed("bwa-mem3")
            if aligner.gpu and cpu_needed <= limit:
                return replace(aligner, gpu=False)
            stand_in = cpu_needed
        if announce:
            fallback = find_native_aligner(tool, job.native_aligners, probe=True)
            name = fallback.binary if fallback else tool
            message = (
                f"Aligning with {name} instead of bwa-mem3: bwa-mem3 needs about "
                f"{stand_in / 1024**3:.2f} GiB of memory, but "
                f"{limit / 1024**3:.2f} GiB is available."
            )
            note = ResultWarning(
                "bwa_mem3_memory",
                message,
                {"aligner": name, "required_bytes": stand_in, "available_bytes": limit},
            )
            if deferred_mem3_notes is None:
                report_mem3_memory_note(note)
            else:
                deferred_mem3_notes.append(note)
        return None
    if compact_only and stand_in <= limit:
        if explicit:
            raise UsageError(
                "Stock bwa-mem3 fits in memory but isn't installed. Install it "
                "or use --aligner bwa. The compact build is for low memory only."
            )
        return None
    if stand_in <= limit:
        return aligner
    if (
        (explicit or compat_bwa)
        and not compact_only
        and aligner.gpu
        and needed("bwa-mem3") <= limit
    ):
        return replace(aligner, gpu=False)
    compact = None
    if compat_bwa:
        compact = (
            aligner.native if compact_only else find_compact_mem3(job.native_aligners)
        )
    if compact is not None:
        size = needed("bwa-mem3-compact")
        if size <= limit:
            logging.info(
                "Using %s: stock bwa-mem3 needs %.2f GiB, compact needs "
                "%.2f GiB including sorting, with %.2f GiB available.",
                compact.binary,
                stand_in / 1024**3,
                size / 1024**3,
                limit / 1024**3,
            )
            return AlignerCommand(tool, compact, options=aligner.options)
        separate = ""
        # Realign extracts FASTQs before staging: a collate bucket beside the
        # mapper would raise the peak that staging lowers. Keep the measured
        # Metal plan where wgse-bwa has one.
        if can_stage and not additional_ram_bytes and (explicit or not _has_metal(job)):
            staged_size = 0
            for sort in _staged_sort_memories(job, memory):
                staged_size = needed("bwa-mem3-compact", sort=sort, staged=True)
                if staged_size <= limit:
                    logging.info(
                        "Using %s in stages: aligning first, then marking "
                        "duplicates and sorting, needs %.2f GiB instead of %.2f GiB, "
                        "with %.2f GiB available. It also needs more temporary "
                        "disk space.",
                        compact.binary,
                        staged_size / 1024**3,
                        size / 1024**3,
                        limit / 1024**3,
                    )
                    return staged_plan(compact, sort, staged_size)
            separate = f" ({staged_size / 1024**3:.2f} GiB in stages)"
        if explicit:
            message = (
                f"Even compact bwa-mem3 needs {size / 1024**3:.2f} GiB "
                f"including sorting{separate}, with {limit / 1024**3:.2f} GiB available. "
                "Lower --threads or --memory, or use --aligner bwa."
            )
            if additional_ram_bytes:
                raise StreamingMemoryUnavailable(message)
            raise WGSExtractError(message)
    if explicit:
        return aligner
    logging.info(
        f"Not using {aligner.binary} in place of {tool}: the alignment is "
        f"estimated to need {stand_in / 1024**3:.1f} GiB with it, more than "
        f"{room}."
    )
    return None


def _has_metal(job: AlignJob) -> bool:
    native = find_native_aligner("bwa", job.native_aligners, probe=True)
    return native is not None and native.gpu == "metal"


def bwa_mem2_memory_model(native_aligners: str | None) -> str:
    """The memory model of bwa-mem2 for a run with this native_aligners
    setting: its Apple Silicon build's when that maps without the .0123 file
    (AlignerCommand.memory_model)."""
    native = find_native_aligner("bwa-mem2", native_aligners, probe=True)
    return AlignerCommand("bwa-mem2", native).memory_model


def bwa_mem2_index_ready(model: str, ref: str) -> bool:
    """Whether ``ref`` has every index file that the aligner of memory
    ``model`` (AlignerCommand.memory_model) reads: bwa-mem3 and wgse-bwa-mem2
    0.5.0 and later don't read the .0123 file."""
    if model in {"bwa-mem3", "bwa-mem3-compact", "wgse-bwa-mem2"}:
        return bwa_mem2.has_bwa_mem3_index(ref)
    return bwa_mem2.has_index(ref)


def bwa_index_suffixes(model: str) -> tuple[str, ...]:
    """Sidecars read by the selected BWA build, including optional ALT data."""
    if model in {"bwa-mem3", "bwa-mem3-compact", "wgse-bwa-mem2"}:
        return (*bwa_mem2.BWA_MEM3_INDEX_SUFFIXES, ".alt")
    if model == "bwa-mem2":
        return (*bwa_mem2.INDEX_SUFFIXES, ".alt")
    return (*bwa_index.INDEX_SUFFIXES, ".alt")


def aligner_gpu_bytes(aligner: AlignerCommand, ref: str, reads: int | None) -> int:
    """What the aligner's GPU backend (Metal or CUDA) needs beyond its CPU estimate."""
    if not aligner.gpu:
        return 0
    if aligner.engine == "bwa":
        return bwa_gpu_memory(ref, reads, dense_sa_file=aligner.dense_sa is not None)
    if aligner.engine == "bwa-mem3":
        cuda = aligner.native is not None and aligner.native.gpu == "cuda"
        return BWA_MEM3_CUDA_BYTES if cuda else BWA_MEM3_METAL_BYTES
    if aligner.engine == "minimap2":
        return MINIMAP2_CUDA_BYTES
    return 0


def bwa_mem3_command(job: AlignJob) -> AlignerCommand:
    """How to run --aligner bwa-mem3: wgse-bwa-mem3 (on Windows, Apple Silicon and
    Linux x86-64), else bwa-mem3 from PATH or its Pixi environment, writing
    bwa's records (--compat=bwa-mem) or, with --fast, its faster preset's."""
    options = (BWA_MEM3_FAST,) if job.fast else ("--compat=bwa-mem",)
    windows_failure = None
    if windows_mem3() and native_setting(job.native_aligners) != "off":
        try:
            native = installed_build("bwa-mem3")
        except NativeAlignerUnusable as error:
            windows_failure = str(error)
            native = None
    else:
        native = find_native_aligner("bwa-mem3", job.native_aligners)
    if native is not None:
        return AlignerCommand(
            "bwa-mem3", native, gpu=native.gpu is not None, options=options
        )
    failure = None
    if get_tool_path("bwa-mem3") is None or (failure := bwa_mem3_failure()):
        if not job.fast and (compact := find_compact_mem3(job.native_aligners)):
            return AlignerCommand("bwa-mem3", compact, options=options)
        option = "--aligner bwa-mem3" if job.aligner == "bwa-mem3" else "--fast"
        otherwise = (
            "drop --fast"
            if option == "--fast"
            else "align with --aligner auto" + (" without --fast" if job.fast else "")
        )
        if failure:
            # #727: a build that crashes at startup would otherwise fail the
            # alignment pipeline with a bare signal.
            raise WGSExtractError(
                f"{option} needs bwa-mem3, and the installed one can't run: "
                f"{failure}. Install a bwa-mem3 that runs here, or {otherwise}."
            )
        if (
            native_setting(job.native_aligners) == "off"
            and "bwa-mem3" in platform_binaries()
            and build_path("wgse-bwa-mem3")
        ):
            raise WGSExtractError(
                f"{option} needs bwa-mem3: wgse-bwa-mem3 is installed, but "
                "native_aligners is off (use --native-aligners auto), and "
                f"bwa-mem3 isn't installed. Or {otherwise}."
            )
        if windows_failure:
            raise WGSExtractError(
                f"{option} needs the Experimental wgse-bwa-mem3 package: "
                f"{windows_failure}. Use --aligner bwa-mem2 or bwa without --fast."
            )
        install = pixi_install_command("bwa-mem3") or (
            "pixi install --locked -e bwa-mem3"
        )
        raise WGSExtractError(
            f"{option} needs wgse-bwa-mem3 (Apple Silicon, Linux x86-64) or bwa-mem3 "
            f"(Bioconda: `{install}`); for "
            f"wgse-bwa-mem3, {INSTALL_HINT}. Or {otherwise}."
        )
    return AlignerCommand("bwa-mem3", options=options)


def require_bwa_mem3_index(ref: str) -> None:
    """bwa-mem3 maps with bwa-mem2's index, which it doesn't build here."""
    if not bwa_mem2.has_bwa_mem3_index(ref):
        missing = ", ".join(
            s for s in bwa_mem2.BWA_MEM3_INDEX_SUFFIXES if not Path(ref + s).is_file()
        )
        raise UsageError(
            f"bwa-mem3 maps with bwa-mem2's index, and {ref} has none "
            f"({missing or 'its build is incomplete'}). Make it with "
            f"`wgsextract ref index --aligner bwa-mem2 --ref {ref}` (or "
            f"`wgse-bwa-mem3 index {ref}`), or align with --aligner bwa."
        )

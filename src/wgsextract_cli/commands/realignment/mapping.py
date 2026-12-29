"""Resumable alignment and index publication."""

import logging
from collections.abc import Callable, Mapping
from functools import cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from wgsextract_cli.commands.reads import align as align_cmd
from wgsextract_cli.core.alignment.read_counts import (
    alignment_sample,
    fastq_input_statistics,
)
from wgsextract_cli.core.alignment.samtools_commands import (
    regular_files_bytes,
    sort_memory,
)
from wgsextract_cli.core.chunked_alignment import (
    discard_chunk_workspace,
    preserve_finished_chunks,
    read_chunk_checkpoint,
)
from wgsextract_cli.core.native_aligners import (
    AlignerCommand,
    find_native_aligner,
    fixes_mem2_start,
    native_gpu_preference,
    on_windows_x64,
)
from wgsextract_cli.core.results import current_result
from wgsextract_cli.core.steps import Decision, Step, StepJournal, StepRun
from wgsextract_cli.core.utils import (
    get_resource_defaults,
)
from wgsextract_cli.core.warnings import indexed_read_count

from .._extract_helpers import collate_working_memory
from .preparation import (
    RealignJob,
)
from .resources import (
    _short_read_plan,
)

# Whether the aligner that wrote bwa-mem2's records had the reference-start fix
# (AlignerCommand.record).
_MEM2_START_FIXED = "bwa_mem2_reference_start_fixed"


def _align_tools(aligner: str, platform: str | None, gpu: bool) -> list[str]:
    """The tools whose versions shape an alignment (bwa may become bwa-mem2)."""
    if gpu:
        return ["samtools", "pbrun"]
    tools = {
        "bwa": ["bwa", "bwa-mem2", "samblaster"],
        "bwa-mem2": ["bwa-mem2", "samblaster"],
        "bwa-mem3": ["bwa-mem3", "samblaster"],
        "minimap2": ["minimap2"],
        "pbmm2": ["pbmm2"],
    }.get(aligner, [aligner])
    if platform != "ultima":
        return ["samtools", *tools]
    from wgsextract_cli.core.gatk_engines import resolve_gatk_tool

    gatk_tool, _ = resolve_gatk_tool()
    return ["samtools", *tools, gatk_tool]


def reject_affected_mem2(
    job: Any, aligner: str, target: str | None, reads: Mapping[str, str | None]
) -> Callable[[Mapping[str, Any]], str | None] | None:
    """Reject a finished alignment that a bwa-mem2 or bwa-mem3 without the
    reference-start fix (#3067) made, when this run would use one with it.

    Which one runs depends on the memory free, so the build that ran is
    recorded and today's is planned, not taken from what is installed."""
    automatic = aligner == "bwa" and align_cmd.requested_aligner(job) == "auto"
    if (
        job.gpu
        or not (aligner == "bwa-mem2" or automatic)
        or not target
        or not Path(target).is_file()
    ):
        return None

    # One answer per step: free memory can change between two checks of it.
    @cache
    def fixed_build() -> str | None:
        plan = _current_plan(job, target, reads, streaming=True)
        fixed = plan.tool == "bwa-mem2" and plan.fixes_mem2_start
        return plan.binary if fixed else None

    def reject(metrics: Mapping[str, Any]) -> str | None:
        if metrics.get("aligner") not in (None, "bwa-mem2"):
            return None
        fixed = metrics.get(_MEM2_START_FIXED)
        if fixed is None:  # recorded before the fix
            fixed = fixes_mem2_start(
                metrics.get("native_aligner"), metrics.get("native_aligner_version")
            )
        if fixed or not (binary := fixed_build()):
            return None
        return (
            "its bwa-mem2 build can misplace reads near the start of the first "
            f"reference sequence, which {binary} fixes"
        )

    return reject


def _align_step(
    job: RealignJob,
    aligner: str,
    target: str | None,
    out_path: str,
    reads: dict[str, str | None],
) -> Step:
    """The alignment step: map, mark duplicates and sort into out_path.
    Its reads are the input BAM/CRAM, also when they reach the aligner through
    extracted FASTQs (_run_steps reruns it whenever extraction reruns)."""
    reference = target if target and Path(target).is_file() else None
    return Step(
        "align",
        inputs={
            **reads,
            "reference": reference,
            "input_reference": job.input_ref,
        },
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
            # Only when set, so earlier runs' journals still match.
            **({"fast": True} if job.fast else {}),
            **(
                {"prefer_native_gpu": True}
                if aligner in align_cmd.BWA_ALIGNERS
                and _records_native_gpu_preference(job, target, reads)
                else {}
            ),
        },
        tools=_align_tools(aligner, job.platform, bool(job.gpu)),
        # 2: a CRAM's chunked realign could drop unplaced reads (#655).
        version=2 if aligner == "minimap2" and _is_cram(job.input) else 1,
        reject=reject_affected_mem2(job, aligner, target, reads),
    )


def _records_native_gpu_preference(
    job: RealignJob, target: str | None, reads: dict[str, str | None]
) -> bool:
    """Key Windows CUDA policy or an explicit override of a GPU RAM limit."""
    preference = native_gpu_preference(job.prefer_native_gpu)
    tool = align_cmd.short_read_tool(job)
    if on_windows_x64():
        # Use the same CUDA availability signal as alignment. Leave RAM and
        # commit estimates, including any streaming reserve, to execution.
        if preference is False or job.gpu or tool != "bwa":
            return False
        native = find_native_aligner("bwa", job.native_aligners, probe=True)
        return native is not None and native.cuda_available
    if (
        preference is not True
        or job.gpu
        or not target
        or not Path(target).is_file()
        or tool not in align_cmd.BWA_ALIGNERS
    ):
        return False
    plan = _current_plan(job, target, reads)
    # Installing a shipped package must not turn an existing config preference
    # into a new journal setting for an already completed upstream alignment.
    if job.prefer_native_gpu is None and plan.native and plan.native.packaged:
        return False
    return (
        plan.memory_decision is not None and plan.memory_decision.reason == "prefer_gpu"
    )


def _current_plan(
    job: Any,
    target: str,
    reads: Mapping[str, str | None],
    *,
    streaming: bool = False,
) -> AlignerCommand:
    """How BWA-MEM would run with the memory free now; ``streaming`` counts
    the collation beside it when realign would stream the input."""
    threads, memory = get_resource_defaults(job.threads, job.memory)
    r1, r2 = reads.get("fastq_r1"), reads.get("fastq_r2")
    paths = [path for path in (r1, r2) if path] or [job.input]
    paired = bool(r2) or not r1
    statistics = fastq_input_statistics(r1, r2) if r1 else None
    count = statistics.reads if statistics else indexed_read_count(job.input, threads)
    read_length = statistics.read_length if statistics else None
    collate = 0
    if streaming and not r1 and not job.keep_fastq and job.platform != "ultima":
        from .steps import _streaming_memory_fits

        sample = alignment_sample(job.input) if not _is_cram(job.input) else None
        read_length = sample.read_length if sample else None
        collate = collate_working_memory(
            job.input,
            threads,
            memory,
            records=count,
            max_record_bytes=sample.max_record_bytes if sample else None,
        )
        if not _streaming_memory_fits(
            job, target, threads, memory, count, read_length, collate,
            bwa=True, minimap2=False, paired=paired,
        ):  # fmt: skip
            collate = 0
    plan, _ = _short_read_plan(
        job,
        target,
        threads=threads,
        memory=sort_memory(threads, memory, input_bytes=regular_files_bytes(paths)),
        samblaster=align_cmd.duplicate_marker(paired=paired) == "samblaster",
        reads=count,
        read_length=read_length,
        additional_ram_bytes=collate,
    )
    return plan


def _is_cram(path: str) -> bool:
    return urlsplit(path).path.lower().endswith(".cram")


def _index_path(out_path: str) -> str:
    return out_path + (".crai" if out_path.endswith(".cram") else ".bai")


def _index_step(out_path: str) -> Step:
    return Step(
        "index",
        inputs={"alignment": out_path},
        outputs=[_index_path(out_path)],
        tools=["samtools"],
    )


def _align(
    journal: StepJournal,
    decision: Decision,
    run: Callable[[Callable[[], None]], None],
    *,
    chunked: bool = False,
) -> None:
    """Journal alignment only once preflight passes and the mapper is ready."""
    output = Path(decision.step.outputs[0])
    forced = journal.policy.forced("align")
    keep_partial = chunked and decision.partial
    # Switching to FASTQ or another backend can bypass ChunkedAlignment
    # entirely. Check before either the mapper or journal.start can clean up.
    if (
        not keep_partial
        and not forced
        and (decision.record or {}).get("status") == "running"
    ):
        workdir = Path(f"{output}.chunks")
        if workdir.is_dir():
            preserve_finished_chunks(
                workdir, read_chunk_checkpoint(workdir), published=output
            )
    aligning: StepRun | None = None

    def before_write() -> None:
        nonlocal aligning
        if forced and not chunked:
            discard_chunk_workspace(output)
        aligning = journal.start(decision, keep_partial=keep_partial)

    run(before_write)
    assert aligning is not None
    _finish_alignment(journal, aligning)


# The index form is provenance, not a mapping setting: switching between
# verified and private indexes must preserve the released resume keys.
_INDEX_PROVENANCE = ("minimap2_index", "minimap2_chunk_indexes")


def _finish_alignment(journal: StepJournal, aligning: StepRun) -> None:
    aligning.metrics["aligner"] = current_result().metrics.get("aligner")
    aligning.metrics.update(_native_aligner_metrics(current_result().metrics))
    for key in _INDEX_PROVENANCE:
        if key in current_result().provenance.params:
            aligning.metrics[key] = current_result().provenance.params[key]
    journal.finish(aligning)
    index = journal.check(_index_step(str(aligning.decision.step.outputs[0])))
    journal.finish(journal.start(index, keep_partial=True, already_written=True))


def _resume_alignment(
    journal: StepJournal,
    decision: Decision,
    out_path: str,
    target: str | None,
    threads: str,
) -> None:
    """Finish from a completed align step: index the output unless the index
    step is complete, then report the alignment as this run's output."""
    for key in _INDEX_PROVENANCE:
        if key in decision.metrics:
            current_result().provenance.params[key] = decision.metrics[key]
    indexing = journal.decide(_index_step(out_path))
    if journal.dry_run:
        from .stage_plan import reused_alignment

        reused_alignment(decision, indexing, out_path)
        return
    if indexing.run:
        with journal.running(indexing):
            logging.info("Indexing %s ...", out_path)
            align_cmd._index_output(out_path, threads=threads)
    aligner = str(decision.metrics.get("aligner") or "aligner")
    align_cmd.record_alignment(out_path, aligner, target or "")
    native = _native_aligner_metrics(decision.metrics)
    current_result().add_metrics(**native)
    if native.get("native_aligner") and native.get("native_aligner_version"):
        # The build that made the alignment, not whichever is installed now.
        current_result().record_tool_version(
            str(native["native_aligner"]), str(native["native_aligner_version"])
        )
    if native.get("bwa_mem3_mode") == "fast":
        align_cmd.warn_bwa_mem3_fast(str(native.get("native_aligner") or "bwa-mem3"))


def _native_aligner_metrics(metrics: Mapping[str, Any]) -> dict[str, Any]:
    """The metrics naming the Apple Silicon aligner build that made an
    alignment, and bwa-mem3's output mode (AlignerCommand.record), kept in
    the journal for a resume, including the native_aligner-prefixed memory
    decision, estimate/budget bytes and requested/actual sort memory."""
    return {
        key: value
        for key, value in metrics.items()
        if key.startswith("native_aligner")
        or key in ("bwa_mem3_mode", _MEM2_START_FIXED)
    }

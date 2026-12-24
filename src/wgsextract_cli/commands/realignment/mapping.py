"""Resumable alignment and index publication."""

import logging
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from wgsextract_cli.commands.reads import align as align_cmd
from wgsextract_cli.core.alignment.read_counts import fastq_input_statistics
from wgsextract_cli.core.alignment.samtools_commands import (
    regular_files_bytes,
    sort_memory,
)
from wgsextract_cli.core.chunked_alignment import (
    discard_chunk_workspace,
    preserve_finished_chunks,
    read_chunk_checkpoint,
)
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.native_aligners import (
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

from .preparation import (
    RealignJob,
)
from .resources import (
    _short_read_plan,
)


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


# The align step's setting for the reference-start fix (#3067) of the installed
# builds that can write bwa-mem2's records.
_MEM2_START_FIX = "bwa_mem2_reference_start_fix"
# The first Windows bwa-mem2 package builds with it. Their version stays 2.3.
_MEM2_START_FIX_BUILDS = {"wgse_": 4, "wgse_arm64_": 2}


def _mem2_package_fixed() -> bool:
    """Whether the bwa-mem2 on PATH is our Windows package with the fix."""
    path = get_tool_path("bwa-mem2")
    if path is None:
        return False
    from wgsextract_cli.core.readiness.components import package_build

    match = re.fullmatch(
        r"(wgse_(?:arm64_)?)(\d+)", package_build(path, "bwa-mem2") or ""
    )
    return bool(match and int(match[2]) >= _MEM2_START_FIX_BUILDS[match[1]])


def mem2_start_fix_params(job: Any, aligner: str) -> dict[str, str]:
    """Key an alignment that can have bwa-mem2's records by which installed
    builds have the reference-start fix. Empty when none does, so journals
    written before the fix match until a fixed build is installed.

    Whether bwa-mem3 stands in depends on the memory free when mapping starts,
    so "bwa-mem3" (only that build is fixed) differs from "yes"."""
    automatic = aligner == "bwa" and align_cmd.requested_aligner(job) == "auto"
    if job.gpu or not (aligner == "bwa-mem2" or automatic):
        return {}
    native = find_native_aligner("bwa-mem2", job.native_aligners, probe=True)
    if native.fixes_mem2_start if native else _mem2_package_fixed():
        return {_MEM2_START_FIX: "yes"}
    # Ultima reads never use bwa-mem3 (bwa_mem3_build).
    stand_in = (
        None
        if job.platform == "ultima"
        else find_native_aligner("bwa-mem3", job.native_aligners, probe=True)
    )
    if stand_in and stand_in.fixes_mem2_start:
        return {_MEM2_START_FIX: "bwa-mem3"}
    return {}


def keep_unaffected_alignment(journal: StepJournal, step: Step) -> None:
    """Don't rerun a finished alignment only because the installed builds'
    reference-start fix changed when it has bwa's records or a fixed build
    made it."""
    metrics = journal.recorded_metrics("align")
    aligner = metrics.get("aligner")
    if aligner not in align_cmd.BWA_ALIGNERS or (
        aligner == "bwa-mem2"
        and not fixes_mem2_start(
            metrics.get("native_aligner"), metrics.get("native_aligner_version")
        )
    ):
        return
    current = {k: v for k, v in step.params.items() if k == _MEM2_START_FIX}
    journal.migrate_params(
        "align",
        lambda params: {
            **{k: v for k, v in params.items() if k != _MEM2_START_FIX},
            **current,
        },
        version=step.version,
        tools=step.tools,
    )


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
            **mem2_start_fix_params(job, aligner),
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
    threads, memory = get_resource_defaults(job.threads, job.memory)
    r1, r2 = reads.get("fastq_r1"), reads.get("fastq_r2")
    paths = [path for path in (r1, r2) if path] or [job.input]
    memory = sort_memory(threads, memory, input_bytes=regular_files_bytes(paths))
    statistics = fastq_input_statistics(r1, r2) if r1 else None
    count = statistics.reads if statistics else indexed_read_count(job.input, threads)
    plan, _ = _short_read_plan(
        job,
        target,
        threads=threads,
        memory=memory,
        samblaster=align_cmd.duplicate_marker(paired=bool(r2) or not r1)
        == "samblaster",
        reads=count,
        read_length=statistics.read_length if statistics else None,
    )
    # Installing the Mac package must not turn an existing config preference
    # into a new journal setting for an already completed upstream alignment.
    if job.prefer_native_gpu is None and plan.native and plan.native.packaged:
        return False
    return (
        plan.memory_decision is not None and plan.memory_decision.reason == "prefer_gpu"
    )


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
        if key.startswith("native_aligner") or key == "bwa_mem3_mode"
    }

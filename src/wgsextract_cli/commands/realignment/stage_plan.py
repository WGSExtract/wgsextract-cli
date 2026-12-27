"""Read-only, per-filesystem dry-run estimates, separate from runtime guards."""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from wgsextract_cli.commands.reads import align as align_cmd
from wgsextract_cli.core._resource_inputs import (
    _disk_space,
    alignment_index_bytes,
    long_read_index_applies,
    long_read_index_bytes,
)
from wgsextract_cli.core.alignment.read_counts import fastq_input_statistics
from wgsextract_cli.core.atomic_output import atomic_outputs_enabled
from wgsextract_cli.core.gatk_engines import resolve_gatk_tool
from wgsextract_cli.core.ref_library.assets import read_fai_lengths
from wgsextract_cli.core.remote_input import is_url, shown
from wgsextract_cli.core.resource_estimates import GIB, estimate_resources
from wgsextract_cli.core.results import current_result, human_output
from wgsextract_cli.core.steps import Decision
from wgsextract_cli.core.temp_directory import configured_temp_directory
from wgsextract_cli.core.warnings import indexed_read_count

from .mapping import _index_path
from .preparation import RealignJob
from .resources import (
    _long_read_disk,
    _short_read_disk,
    _short_read_plan,
    try_direct_realign,
)


def _ultima_gatk_available() -> bool:
    tool, _ = resolve_gatk_tool()
    return align_cmd.get_tool_path(tool) is not None


_Kind = Literal["input", "retained", "temporary", "new_result"]
_KINDS: tuple[_Kind, ...] = ("input", "retained", "temporary", "new_result")


def local_bytes(path: str) -> int | None:
    if is_url(path):
        return None
    try:
        return Path(path).stat().st_size if Path(path).is_file() else 0
    except OSError:
        return None


@dataclass(frozen=True)
class Space:
    path: str
    kind: _Kind
    bytes: int | None
    additional: bool = True
    replacement: bool = False
    credit: int = 0


def existing(path: str, kind: _Kind = "input", *, replacement: bool = False) -> Space:
    return Space(path, kind, local_bytes(path), False, replacement)


def publication_path(path: str, *, atomic: bool) -> str:
    """Atomic writers replace a directory entry, not a symlink's target."""
    return str(Path(path).parent) if atomic else path


def long_read_index_lengths(
    aligner: str, preset: str, output_format: str, reference: str | None
) -> tuple[int, ...] | None:
    """The reference's contig lengths when a new index takes the long-read
    allowance (the estimator's own predicate), else None."""
    if not long_read_index_applies(aligner, preset, output_format):
        return None
    return tuple(read_fai_lengths(reference).values()) if reference else ()


def index_allowance(
    output: int | None, long_read_lengths: tuple[int, ...] | None
) -> int | None:
    if long_read_lengths is None:
        return alignment_index_bytes(output)
    return long_read_index_bytes(output, long_read_lengths)


def new_alignment(
    path: str,
    amount: int | None,
    *,
    atomic: bool,
    long_read_lengths: tuple[int, ...] | None = None,
) -> list[Space]:
    return [
        Space(publication_path(path, atomic=atomic), "new_result", amount),
        Space(
            publication_path(_index_path(path), atomic=atomic),
            "new_result",
            index_allowance(amount, long_read_lengths),
        ),
    ]


def _sum(values: list[int | None]) -> int | None:
    return None if None in values else sum(v for v in values if v is not None)


def _size(amount: int | None) -> str:
    if amount is None:
        return "unknown"
    if amount < GIB // 100:
        return f"{amount:,} B"
    return f"{amount / GIB:,.2f} GiB"


class StagePlan:
    def __init__(self, backend: str, *notes: str) -> None:
        self.backend = backend
        self.notes = list(notes)
        self.stages: list[dict[str, object]] = []
        self._locations: dict[str, tuple[object, int | None]] = {}
        self._peaks: dict[object, tuple[list[str], int | None, int | None]] = {}
        self._lines = [f"Realign disk plan ({backend}; estimates, not a reservation):"]

    def _location(self, path: str) -> tuple[object, int | None]:
        if path not in self._locations:
            self._locations[path] = (
                (shown(path), None) if is_url(path) else _disk_space(path)
            )
        return self._locations[path]

    def add(
        self,
        stage: str,
        action: str,
        *phases: list[Space],
        fused: tuple[str, ...] = (),
        reason: str | None = None,
    ) -> None:
        # A fused stage can peak at different moments on different volumes.
        grouped: dict[object, list[list[Space]]] = {}
        for i, phase in enumerate(phases):
            for entry in phase:
                device, _ = self._location(entry.path)
                grouped.setdefault(device, [[] for _ in phases])[i].append(entry)
        volumes = []
        displayed = f" ({'+'.join(fused)} fused)" if fused else ""
        self._lines.append(
            f"  {stage}{displayed}: {action}" + (f" — {reason}" if reason else "")
        )
        for device, windows in grouped.items():
            paths = list(
                dict.fromkeys(
                    shown(e.path) if is_url(e.path) else e.path
                    for w in windows
                    for e in w
                )
            )
            free = next(self._location(w[0].path)[1] for w in windows if w)

            requirements = [_sum([e.bytes for e in w if e.additional]) for w in windows]
            remaining = _max(
                [
                    None if need is None else max(0, need - sum(e.credit for e in w))
                    for need, w in zip(requirements, windows, strict=True)
                ]
            )
            replacement = _max(
                [_sum([e.bytes for e in w if e.replacement]) for w in windows]
            )
            old_paths, old_peak, _ = self._peaks.get(device, ([], 0, free))
            self._peaks[device] = (
                list(dict.fromkeys([*old_paths, *paths])),
                _max([old_peak, remaining]),
                free,
            )
            sizes = {
                f"{kind}_bytes": _max(
                    [_sum([e.bytes for e in w if e.kind == kind]) for w in windows]
                )
                for kind in _KINDS
            }
            volumes.append(
                {
                    "paths": paths,
                    **sizes,
                    "atomic_replacement_bytes": replacement,
                    **_requirement(remaining, free),
                }
            )
            amounts = ", ".join(
                f"{kind.replace('_', ' ')} {_size(sizes[f'{kind}_bytes'])}"
                for kind in _KINDS
            )
            if replacement:
                amounts += f"; existing atomic replacement {_size(replacement)}"
            self._lines.append(
                f"    {', '.join(paths)}: {amounts}; "
                f"remaining {_size(remaining)} / free {_size(free)}"
                + (
                    " (short)"
                    if remaining is not None and free is not None and remaining > free
                    else ""
                )
            )
        self.stages.append(
            {
                "stage": stage,
                "backend": self.backend,
                "action": action,
                "reason": reason,
                "fused": list(fused),
                "volumes": volumes,
            }
        )

    def index(
        self,
        decision: Decision,
        out_path: str,
        output: int | None,
        *,
        new: bool,
        alignment_atomic: bool = False,
        long_read_lengths: tuple[int, ...] | None = None,
    ) -> None:
        index_path = _index_path(out_path)
        if decision.run:
            atomic = atomic_outputs_enabled() or alignment_atomic
            self.add(
                "index",
                "run",
                [
                    Space(
                        publication_path(out_path, atomic=alignment_atomic),
                        "input",
                        output,
                        False,
                    ),
                    existing(index_path, "retained", replacement=atomic),
                    Space(
                        publication_path(index_path, atomic=atomic),
                        "new_result",
                        index_allowance(output, long_read_lengths),
                    ),
                ],
                reason="index space allowance; usually written with alignment"
                if new
                else None,
            )
        else:
            self.add(
                "index",
                "reuse",
                [existing(out_path), existing(index_path, "retained")],
                reason=decision.reason,
            )

    def emit(self) -> None:
        result = current_result()
        volumes = [
            {"paths": paths, **_requirement(remaining, free)}
            for paths, remaining, free in self._peaks.values()
        ]
        result.set_details(
            {
                **(result.details or {}),
                "stage_plan": {
                    "schema_version": 1,
                    "backend": self.backend,
                    "stages": self.stages,
                    "volumes": volumes,
                    "notes": self.notes,
                },
            }
        )
        self._lines.append("  Peak remaining per filesystem (do not sum stage peaks):")
        for paths, remaining, free in self._peaks.values():
            path = next(
                (p for p in paths if not is_url(p) and Path(p).is_dir()), paths[0]
            )
            self._lines.append(f"    {path}: {_size(remaining)} / free {_size(free)}")
        self._lines.extend(f"  {note}" for note in self.notes)
        human_output("\n".join(self._lines))


def _max(values: list[int | None]) -> int | None:
    return (
        None if None in values else max((v for v in values if v is not None), default=0)
    )


def _requirement(remaining: int | None, free: int | None) -> dict[str, object]:
    return {
        "remaining_bytes": remaining,
        "free_bytes": free,
        "fits": None if remaining is None or free is None else remaining <= free,
    }


def reused_alignment(align: Decision, index: Decision, out_path: str) -> None:
    plan = StagePlan(str(align.metrics.get("aligner") or align.step.params["aligner"]))
    plan.add("align", "reuse", [existing(out_path, "retained")], reason=align.reason)
    plan.index(index, out_path, local_bytes(out_path), new=False)
    plan.emit()


def planning_read_count(path: str, threads: str) -> int | None:
    if path.lower().endswith(".cram"):
        # A CRAM count can walk every container or fall back to decoding.
        return None
    return indexed_read_count(path, threads)


def plan_short_reads(
    job: RealignJob,
    align: Decision,
    index: Decision,
    extract: Decision | None,
    *,
    reference: str | None,
    outdir: str,
    threads: str,
    memory: str,
    fastqs: tuple[str, ...],
    streaming: bool,
    fused: bool,
    reads: int | None,
    read_length: float | None = None,
    collate_ram: int = 0,
    fallback: str | None = None,
) -> None:
    selected = str(align.step.params["aligner"])
    out_path = str(align.step.outputs[0])
    scratch = configured_temp_directory() or outdir
    need_extract = bool(extract and extract.run)
    map_fastqs = fastqs and not need_extract and not fused
    if map_fastqs:
        stats = fastq_input_statistics(
            fastqs[0], fastqs[1] if len(fastqs) > 1 else None
        )
        if stats is not None:
            reads, read_length = stats.reads, stats.read_length
    collate, fastq, spill, output = _short_read_disk(
        job.input,
        need_extract,
        reads,
        streaming=streaming,
    )
    backend = "parabricks" if job.gpu else selected
    staged = False
    paired = len(fastqs) == 2
    model = selected
    inputs = list(fastqs) if map_fastqs else [job.input]
    sorting = filled = memory
    if (
        selected in align_cmd.BWA_ALIGNERS
        and not job.gpu
        and reference
        and Path(reference + ".fai").is_file()
    ):
        filled = align_cmd.sort_memory(
            threads,
            memory,
            input_bytes=align_cmd.regular_files_bytes(inputs),
            log=False,
        )
        command, sorting = _short_read_plan(
            job,
            reference,
            threads=threads,
            memory=filled,
            samblaster=align_cmd.duplicate_marker(paired=paired) == "samblaster",
            reads=reads,
            read_length=read_length,
            additional_ram_bytes=collate_ram,
        )
        backend, model, staged = command.engine, command.memory_model, command.staged
    plan = StagePlan(backend)
    if backend == "bwa" and not staged and sorting != filled:
        plan.notes.append(f"Estimated BWA sort memory per thread: {sorting}.")
    if job.input.lower().endswith(".cram"):
        plan.notes.append(
            "Short-read CRAM estimates use input size without counting CRAM records."
        )
    if fallback:
        plan.notes.append(fallback)
    if job.gpu:
        plan.notes.append(
            "Parabricks scratch uses the short-read guard's allowance, not a container measurement."
        )
    source = existing(job.input)
    references = [
        existing(path)
        for path in dict.fromkeys((reference, job.input_ref))
        if path and Path(path).is_file()
    ]
    dest_fastq = str(Path(fastqs[0]).parent) if fastqs else outdir
    cached = [existing(path, "retained", replacement=need_extract) for path in fastqs]
    new_fastq = Space(dest_fastq, "retained" if job.keep_fastq else "temporary", fastq)
    atomic = staged or atomic_outputs_enabled()
    previous = existing(out_path, "retained", replacement=atomic)
    # Use the per-read estimator for direct CRAM, GATK and staged alignment;
    # the ordinary short-read guard intentionally keeps its older allowance.
    workspace = (
        str(align_cmd.workspace_path(out_path)) if staged and align.partial else None
    )
    retire_fastqs = (
        fastqs
        if staged
        and extract
        and not extract.run
        and not job.keep_fastq
        and extract.metrics.get("temporary") is True
        else ()
    )
    estimate = estimate_resources(
        "realign",
        input_paths=inputs,
        output_dir=outdir,
        temp_dir=scratch,
        reference=reference,
        threads=threads,
        memory=sorting,
        aligner=model,
        reads=reads,
        read_length=read_length,
        platform=job.platform,
        output_format=job.format,
        output_profile=job.output_profile or "default",
        duplicate_marking=(
            "gatk-flow"
            if job.platform == "ultima" and _ultima_gatk_available()
            else None
        ),
        staged=staged,
        staged_workspace=workspace,
        extract_fastq=need_extract,
        keep_fastq=job.keep_fastq,
        fastq_dir=dest_fastq,
        retire_fastqs=retire_fastqs,
    )
    if (
        staged
        and reference
        and try_direct_realign(
            job,
            estimate,
            align_cmd.workspace_path(out_path),
            reference=reference,
            outdir=outdir,
            threads=threads,
            memory=filled,
            reads=reads,
            read_length=read_length,
            input_paths=inputs,
            need_extract=need_extract,
            additional_ram_bytes=collate_ram,
            ram_required=command.gpu,
        )
    ):
        return plan_short_reads(
            job,
            align,
            index,
            extract,
            reference=reference,
            outdir=outdir,
            threads=threads,
            memory=memory,
            fastqs=fastqs,
            streaming=streaming,
            fused=fused,
            reads=reads,
            read_length=read_length,
            collate_ram=collate_ram,
            fallback="Not enough space for staged alignment; planning a direct CPU alignment.",
        )
    components = {
        key: amount
        for row in estimate.resources
        if row.resource == "disk" and row.paths
        for key, amount in row.components.items()
    }
    if job.format == "CRAM" or staged or map_fastqs:
        output = (
            components.get("output", output)
            if not staged
            else next(
                (
                    amount
                    for phase in estimate.disk_phases
                    for _, key, amount in phase
                    if key == "output" and amount is not None
                ),
                output,
            )
        )
    if map_fastqs:
        spill = components.get("temporary", spill)
    elif job.platform == "ultima":
        spill = max(spill, components.get("temporary", 0))
    if align_cmd.is_long_read(job) and job.r1:
        disk = _long_read_disk(
            job.r1,
            output_format=job.format,
            threads=threads,
            memory=memory,
        )
        spill, output = disk.spill, disk.output
    index_lengths = long_read_index_lengths(
        selected, align_cmd._minimap2_preset(job), job.format, reference
    )
    if need_extract:
        extraction_inputs = [source, *references, *cached, previous]
        collating = Space(scratch, "temporary", collate)
        # On one volume collate drains as the compressed FASTQs grow. For
        # split volumes retain the guard's conservative scratch allowance.
        if Path(scratch).stat().st_dev == Path(outdir).stat().st_dev:
            plan.add(
                "extract",
                "run",
                [*extraction_inputs, collating],
                [*extraction_inputs, new_fastq],
            )
        else:
            plan.add("extract", "run", [*extraction_inputs, collating, new_fastq])
    elif extract:
        plan.add("extract", "reuse", cached, reason=extract.reason)

    align_inputs = [*references, previous]
    if fused:
        align_inputs.append(source)
    elif need_extract:
        align_inputs.append(new_fastq)
    else:
        align_inputs.extend(existing(path) for path in fastqs)
    if "reference_indexes" in components and reference:
        align_inputs.append(
            Space(
                str(Path(reference).parent),
                "retained",
                components["reference_indexes"],
            )
        )
    if staged:
        base = [entry for entry in align_inputs if not entry.additional]
        for phase in estimate.disk_phases:
            keys = {key for _, key, _ in phase}
            if "extraction_collate" in keys:
                continue
            stage = next(
                (
                    name
                    for key, name in (
                        ("output", "publish"),
                        ("merge_generation", "merge"),
                        ("sorted_parts", "mark_sort"),
                        ("raw_alignment", "map"),
                    )
                    if key in keys
                ),
                None,
            )
            if stage is None:
                continue
            retired = {path for path, key, _ in phase if key == "retired_fastqs"}
            entries = [entry for entry in base if entry.path not in retired]
            for path, key, amount in phase:
                if key == "existing_checkpoint" and amount is not None:
                    entries.append(
                        Space(path, "retained", -amount, False, credit=-amount)
                    )
                elif key == "retired_fastqs" and amount is not None:
                    entries.append(Space(path, "retained", 0, False, credit=-amount))
                else:
                    entries.append(
                        Space(
                            path,
                            "new_result"
                            if key in {"output", "indexes"}
                            else "retained"
                            if key == "reference_indexes"
                            or (key == "extracted_fastqs" and job.keep_fastq)
                            else "temporary",
                            amount,
                        )
                    )
            if streaming and stage == "map":
                plan.add(
                    stage,
                    "run",
                    [*base, Space(scratch, "temporary", collate)],
                    entries,
                    fused=("extract", "map"),
                    reason="no standalone extract boundary",
                )
            else:
                plan.add(stage, "run", entries)
        if workspace and Path(workspace).is_dir():
            plan.notes.append(
                "Staged checkpoints are provisional until validated by the backend."
            )
        if retire_fastqs:
            plan.notes.append(
                "Journal-owned temporary FASTQs free space after mapping; retained or supplied FASTQs do not."
            )
    else:
        alignment = [
            *align_inputs,
            Space(scratch, "temporary", spill),
            *new_alignment(
                out_path, output, atomic=atomic, long_read_lengths=index_lengths
            ),
        ]
        phases = (
            [[*align_inputs, Space(scratch, "temporary", collate)], alignment]
            if streaming
            else [alignment]
        )
        plan.add(
            "align",
            "run",
            *phases,
            fused=("extract", "map", "sort") if fused else ("map", "sort"),
            reason="no standalone extract boundary" if fused else None,
        )
    plan.index(
        index,
        out_path,
        output,
        new=True,
        alignment_atomic=atomic,
        long_read_lengths=index_lengths,
    )
    plan.emit()

"""Adapt command resource planners to the server's no-work preflight."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal

from wgsextract_cli.api._params import Params
from wgsextract_cli.api._specs.call_variants import (
    CallAllParams,
    CallImputeParams,
    CallSmallParams,
    VcfClair3Params,
    VcfDeepvariantParams,
    VcfGatkParams,
    call_types,
)
from wgsextract_cli.api.vcf_specs.files import VcfCompressParams, VcfSortParams
from wgsextract_cli.core._resource_inputs import _disk_space
from wgsextract_cli.core.alignment.profiles import resolve_alignment_output
from wgsextract_cli.core.alignment.samtools_commands import coordinate_sort_memory
from wgsextract_cli.core.artifact_facts import header_lengths, read_header
from wgsextract_cli.core.config import typed_settings
from wgsextract_cli.core.folder_scope import is_network_path
from wgsextract_cli.core.ref_library.assets import (
    read_fai_lengths,
    reference_library_of,
)
from wgsextract_cli.core.region_selection import region_items, selected_intervals
from wgsextract_cli.core.resource_estimates import (
    CLAIR3_MEMORY,
    Operation,
    PreflightEstimate,
    ResourceEstimate,
    _available_memory,
    calling_hours,
    clair3_hours,
    dv_calling_regions,
    estimate_alignment_index,
    estimate_clair3,
    estimate_imputation,
    estimate_resources,
    estimate_vep_run,
)
from wgsextract_cli.core.resource_policy import get_resource_defaults, stage_thread_plan
from wgsextract_cli.core.temp_directory import configured_temp_directory
from wgsextract_cli.core.utils import UsageError, WGSExtractError
from wgsextract_cli.core.vcf_repair import (
    new_copy_disk_components,
    sort_disk_components,
    vcf_sort_memory_bytes,
)
from wgsextract_cli.core.warnings import expected_seconds

from .path_guard import PathGuard
from .transport import DiskEstimate, Estimate

_STEPS = {
    "reads/align": ["Align reads", "Sort alignment", "Index alignment"],
    "reads/realign": [
        "Prepare reads",
        "Align reads",
        "Sort alignment",
        "Index alignment",
    ],
    "reads/sort": ["Sort reads", "Write sorted alignment", "Index alignment"],
    "reads/index": ["Index alignment"],
    "vcf/index": ["Index variants"],
    "vcf/compress": ["Compress variants", "Index variants"],
    "vcf/sort": ["Sort variants", "Index variants"],
    "annotate/custom": ["Annotate variants"],
    "annotate/chain": ["Annotate variants"],
    "call/sv": ["Call structural variants", "Index variants"],
    "call/cnv": ["Call copy-number variants", "Index variants"],
    "microarray/make": ["Extract genotypes at target sites", "Export microarray files"],
    "annotate/vep": ["Annotate variants with VEP"],
    "call/impute": ["Impute genotypes", "Write and index variants"],
}
_SMALL_STEPS = {
    "snp": ["Call SNPs", "Index variants"],
    "indel": ["Call indels", "Index variants"],
    "gatk": ["Call variants with GATK", "Index variants"],
    "deepvariant": ["Prepare examples", "Run inference", "Write variants"],
    "clair3": ["Call variants with Clair3", "Index variants"],
    "freebayes": ["Call variants with FreeBayes", "Index variants"],
}
_CONVERT_STEPS = {
    "to-bam": ["Convert alignment to BAM", "Index alignment"],
    "to-cram": ["Convert alignment to CRAM", "Index alignment"],
}
_CONVERT_DURATIONS = {
    "to-bam": "CRAMtoBAM",
    "to-cram": "BAMtoCRAM",
}
_MODELED: dict[str, Operation] = {
    "reads/align": "align",
    "reads/realign": "realign",
    "reads/sort": "sort",
}
_DURATIONS = {
    "reads/align": "ButtonAlignBAM",
    "reads/sort": "GenSortedBAM",
    "reads/index": "GenBAMIndex",
    "microarray/make": "ButtonMicroarrayDNA",
}
_MAX_FAI_BYTES = 8 << 20
_NO_DOWNLOADS = frozenset(
    {
        "reads/sort",
        "reads/index",
        "vcf/index",
        "vcf/compress",
        "vcf/sort",
        "annotate/custom",
        "call/impute",
        "annotate/vep",
    }
)


def plan_resources(
    result: Estimate,
    name: str,
    checked: Mapping[str, list[Path]],
    params: Params,
    values: dict[str, Any],
    outdir: str,
    guard: PathGuard,
) -> None:
    small_kind = None
    if isinstance(params, CallSmallParams):
        small_kind = params.caller_kind
        params = params.backend_params()
    convert_kind: Literal["to-bam", "to-cram"] | None = None
    if name == "reads/convert":
        target = getattr(params, "to", None)
        if target == "bam":
            convert_kind = "to-bam"
        elif target == "cram":
            convert_kind = "to-cram"
    if (
        small_kind is None
        and convert_kind is None
        and name not in _STEPS
        and name != "call/all"
    ):
        return
    if (
        name in _NO_DOWNLOADS
        or small_kind in {"snp", "indel"}
        or convert_kind is not None
    ):
        result["download_bytes"] = 0
    if name in {"reads/index", "vcf/index"} and getattr(params, "verify", False):
        result["steps"] = [
            "Verify alignment index"
            if name == "reads/index"
            else "Verify variant index"
        ]
        result["threads"] = 1
        result["output_bytes"] = 0
        return
    result["steps"] = list(
        _SMALL_STEPS[small_kind]
        if small_kind
        else _CONVERT_STEPS[convert_kind]
        if convert_kind
        else _STEPS.get(name, ())
    )
    thread_plan = stage_thread_plan(getattr(params, "threads", None))
    paths = checked.get("input") or checked.get("vcf_input") or []
    path = paths[0] if paths else None
    if isinstance(params, VcfCompressParams):
        if path is not None and params.new_copy and guard.allows(path.parent):
            directory = str(path.parent)
            _, free = _disk_space(directory)
            components = new_copy_disk_components(path)
            row = ResourceEstimate(
                "disk",
                sum(components.values()) if components else None,
                free,
                components or {},
                (directory,),
            )
            notes = (
                ()
                if components
                else ("The expanded size of this gzip file is unknown.",)
            )
            _publish(result, [PreflightEstimate("index", (row,), notes)], guard)
            result["threads"] = 1
        return
    if isinstance(params, VcfSortParams):
        _plan_vcf_sort(result, params, path, outdir, thread_plan.sort, guard)
        return
    reference = _reference(getattr(params, "ref", None), guard)
    temp = configured_temp_directory()
    if temp and is_network_path(temp):
        result["uncertainty"].append("Network temporary storage is not inspected.")
        return
    threads = (
        thread_plan.calling
        if name.startswith("vcf/")
        or name
        in {
            "call/all",
            "call/small",
            "call/cnv",
            "call/sv",
            "annotate/custom",
            "annotate/chain",
        }
        else thread_plan.compression
        if convert_kind is not None
        else thread_plan.sort
    )
    if name in {"reads/index", "vcf/index", "annotate/custom", "annotate/chain"}:
        # A wrapper need not use the caller's general-purpose thread setting.
        if name in {"reads/index", "vcf/index"}:
            result["threads"] = 1
    elif name in {"reads/align", "reads/realign"}:
        # With more than one stage, automatic tuning can use different counts.
        result["threads"] = getattr(params, "threads", None)
    else:
        result["threads"] = threads
    if small_kind in {"snp", "indel"}:
        _duration(result, _small_call_hours(small_kind, params, threads), legacy=True)
    elif (
        action := (
            _CONVERT_DURATIONS[convert_kind]
            if convert_kind is not None
            else _DURATIONS.get(name)
        )
    ) and (name != "microarray/make" or _is_alignment(path)):
        _duration(result, _legacy_hours(action, threads), legacy=True)

    if not outdir or is_network_path(outdir):
        return
    if name == "reads/index" and path is not None and _is_alignment(path):
        _publish(result, [estimate_alignment_index(path)], guard)
    elif isinstance(params, CallAllParams) and path is not None:
        _multi_call(result, params, path, outdir, temp, reference, threads, guard)
    elif isinstance(params, VcfClair3Params) and path is not None:
        _clair3(result, params, path, outdir, temp, reference, threads, guard)
    elif isinstance(params, CallImputeParams):
        _imputation(result, params, threads, guard)
    elif name == "annotate/vep":
        engine = getattr(params, "engine", None)
        if path is not None and not _is_alignment(path) and path.is_file():
            if engine:
                _publish(result, [estimate_vep_run(engine)], guard)
            else:
                from wgsextract_cli.core.vep_engines import ENGINE_NAMES

                _publish(result, [estimate_vep_run(e) for e in ENGINE_NAMES], guard)
                result["uncertainty"].append(
                    "VEP's engine is automatic; RAM uses the larger engine estimate."
                )
        else:
            result["uncertainty"].append(
                "VEP's effective engine and any upstream variant calling are not sized."
            )
    elif (operation := _modeled_operation(name, small_kind, convert_kind)) and (
        _is_alignment(path) or name in {"reads/align", "reads/realign"}
    ):
        plan = _single(
            result, operation, params, values, path, checked, outdir, temp,
            reference, threads,
        )  # fmt: skip
        if plan is not None:
            if operation == "gatk" and temp is None:
                plan = _unplaced_java_scratch(plan)
            _publish(result, [plan], guard)
            if operation in {"align", "realign"}:
                result["memory_bytes"] = None
            if operation in {"align", "realign"} or (
                operation == "deepvariant"
                and path is not None
                and path.suffix.casefold() == ".cram"
            ):
                _partial_disk(result)
    elif name == "microarray/make" and _is_alignment(path):
        result["uncertainty"].append(
            "Targeted microarray calling does not have a disk or peak RAM model."
        )


def _vcf_sort_disk_rows(
    out_dir: str, temp_dir: str, components: Mapping[str, int] | None
) -> list[ResourceEstimate]:
    out_dev, out_free = _disk_space(out_dir)
    temp_dev, temp_free = _disk_space(temp_dir)
    if out_dev == temp_dev:
        paths = (out_dir,) if temp_dir == out_dir else (out_dir, temp_dir)
        return [
            ResourceEstimate(
                "disk",
                sum(components.values()) if components is not None else None,
                out_free,
                dict(components) if components is not None else {},
                paths,
            )
        ]
    if components is None:
        return [
            ResourceEstimate("disk", None, out_free, {}, (out_dir,)),
            ResourceEstimate("disk", None, temp_free, {}, (temp_dir,)),
        ]
    out_comp = {"output": components["output"], "indexes": components["indexes"]}
    temp_size = components["temporary"]
    return [
        ResourceEstimate(
            "disk", sum(out_comp.values()), out_free, out_comp, (out_dir,)
        ),
        ResourceEstimate(
            "disk", temp_size, temp_free, {"temporary": temp_size}, (temp_dir,)
        ),
    ]


def _plan_vcf_sort(
    result: Estimate,
    params: VcfSortParams,
    path: Path | None,
    outdir: str,
    threads: int,
    guard: PathGuard,
) -> None:
    result["threads"] = threads
    temp = configured_temp_directory()
    if temp and is_network_path(temp):
        result["uncertainty"].append("Network temporary storage is not inspected.")
        return
    sort_mem = vcf_sort_memory_bytes(params.memory)
    resources: list[ResourceEstimate] = [
        ResourceEstimate("memory", sort_mem, _available_memory(), {"sort": sort_mem})
    ]
    notes: tuple[str, ...] = ()
    dest_folder = (
        path.parent
        if params.new_copy and path is not None
        else params.output.parent
        if params.output is not None
        else Path(outdir)
        if outdir
        else path.parent
        if path is not None
        else None
    )
    if (
        path is not None
        and dest_folder is not None
        and not is_network_path(str(dest_folder))
        and guard.allows(dest_folder)
    ):
        out_dir = str(dest_folder)
        components = sort_disk_components(path)
        if components is None:
            notes = ("The expanded size of this compressed VCF is unknown.",)
        resources.extend(_vcf_sort_disk_rows(out_dir, temp or out_dir, components))
    _publish(result, [PreflightEstimate("sort", tuple(resources), notes)], guard)


def _is_alignment(path: Path | None) -> bool:
    return path is not None and path.suffix.casefold() in {".bam", ".cram"}


def _reference(path: Path | None, guard: PathGuard) -> str | None:
    if path is None or not guard.allows(path) or not path.is_file():
        return None
    index = Path(f"{path}.fai")
    if not guard.allows(index) or (
        index.exists()
        and (not index.is_file() or index.stat().st_size > _MAX_FAI_BYTES)
    ):
        return None
    return str(path)


def _legacy_hours(action: str, threads: int) -> float | None:
    seconds = expected_seconds(action, str(threads))
    return seconds / 3600 if seconds is not None else None


def _modeled_operation(
    name: str,
    small_kind: str | None,
    convert_kind: Literal["to-bam", "to-cram"] | None = None,
) -> Operation | None:
    if small_kind == "snp":
        return "snp"
    if small_kind == "indel":
        return "indel"
    if small_kind == "gatk":
        return "gatk"
    if small_kind == "deepvariant":
        return "deepvariant"
    if convert_kind is not None:
        return convert_kind
    return _MODELED.get(name)


def _small_call_hours(kind: str, params: Params, threads: int) -> float | None:
    if (
        threads == 1
        or getattr(params, "parallel", None) is False
        or getattr(params, "region", None)
    ):
        return _legacy_hours("ButtonSNPVCF" if kind == "snp" else "ButtonInDelVCF", 1)
    # Actual parallel workers depend on indexed contigs and the sample count.
    return None


def _duration(result: Estimate, hours: float | None, *, legacy: bool = False) -> None:
    if hours is None or hours <= 0:
        return
    result["wall_time_class"] = (
        "under_hour"
        if hours < 1
        else "one_to_four_hours"
        if hours <= 4
        else "over_four_hours"
    )
    if legacy:
        result["uncertainty"].append(
            "Wall-time class is the CLI's coarse workload heuristic, not a forecast for this file."
        )


def _publish(
    result: Estimate, plans: Sequence[PreflightEstimate], guard: PathGuard
) -> None:
    """Keep the peak RAM of sequential steps and conservatively sum their disk."""
    volumes: dict[object, DiskEstimate] = {}
    memory: list[int] = []
    output = 0
    temporary = 0
    for plan in plans:
        if (
            row := next((r for r in plan.resources if r.resource == "memory"), None)
        ) and (row.estimated_bytes is not None):
            memory.append(row.estimated_bytes)
        result["uncertainty"].extend(
            n for n in plan.notes if n not in result["uncertainty"]
        )
        for row in plan.resources:
            if row.resource != "disk" or not (row.paths or row.components):
                continue
            # The core already groups each plan by filesystem. Subplans can
            # touch different directories on the same filesystem.
            key = (
                row.paths
                if len(plans) == 1 or not row.paths
                else _disk_space(row.paths[0])[0]
            )
            disk = volumes.setdefault(
                key, {"paths": [],
                            "estimated_bytes": 0, "available_bytes": row.available_bytes,
                            "components": {}},
            )  # fmt: skip
            disk["paths"].extend(
                p for p in row.paths if p not in disk["paths"] and guard.allows(p)
            )
            needed = disk["estimated_bytes"]
            disk["estimated_bytes"] = (
                None
                if needed is None or row.estimated_bytes is None
                else needed + row.estimated_bytes
            )
            for key, size in row.components.items():
                disk["components"][key] = disk["components"].get(key, 0) + size
                if key in {"output", "indexes", "reference_evidence"}:
                    output += size
                else:
                    temporary += size
    if memory and len(memory) == len(plans):
        result["memory_bytes"] = max(memory)
    if volumes:
        result["disk"] = list(volumes.values())
        result["output_bytes"] = output or None
        if all(d["estimated_bytes"] is not None for d in volumes.values()):
            result["temp_bytes"] = temporary
        if any(
            (needed := d["estimated_bytes"]) is not None
            and (free := d["available_bytes"]) is not None
            and needed > free
            for d in volumes.values()
        ):
            result["diagnostics"].append(
                {"code": "estimated_disk_shortfall", "field": "outdir",
                 "message": "A modeled volume may not have enough free space.",
                 "severity": "warning"}
            )  # fmt: skip


def _partial_disk(result: Estimate, *, temp_unknown: bool = True) -> None:
    for volume in result["disk"] or ():
        volume["estimated_bytes"] = None
    if temp_unknown:
        result["temp_bytes"] = None


def _unplaced_java_scratch(plan: PreflightEstimate) -> PreflightEstimate:
    """Keep Java scratch bytes but do not assign them to the output volume."""
    resources = []
    for row in plan.resources:
        if row.resource != "disk" or "temporary" not in row.components:
            resources.append(row)
            continue
        components = dict(row.components)
        size = components.pop("temporary")
        needed = row.estimated_bytes
        if components:
            resources.append(
                replace(
                    row,
                    components=components,
                    estimated_bytes=None if needed is None else needed - size,
                )
            )
        resources.append(ResourceEstimate("disk", None, None, {"temporary": size}))
    return replace(
        plan,
        resources=tuple(resources),
        notes=(
            *plan.notes,
            "GATK uses system temporary storage for Java scratch; its volume is not resolved.",
        ),
    )


def _single(
    result: Estimate,
    operation: Operation,
    params: Params,
    values: dict[str, Any],
    path: Path | None,
    checked: Mapping[str, list[Path]],
    outdir: str,
    temp: str | None,
    reference: str | None,
    threads: int,
) -> PreflightEstimate | None:
    paths = [str(path)] if path else []
    region = getattr(params, "region", None)
    unknown_memory = False
    kwargs: dict[str, Any] = {}
    if operation in {"align", "realign"}:
        fastqs = checked.get("r1", []) + checked.get("r2", [])
        if fastqs:
            paths = [str(fastq) for fastq in fastqs]
        if operation == "realign" and fastqs:
            result["steps"].remove("Prepare reads")
        kwargs["output_format"] = resolve_alignment_output(
            values.get("format"),
            values.get("output_profile"),
            typed_settings().output_profile,
        )[0]
        result["uncertainty"].append(
            "Alignment disk components omit read preparation and reference indexes; "
            "engine selection and peak RAM are not modeled here."
        )
    elif operation == "sort" and path is not None:
        kwargs["output_format"] = path.suffix[1:].upper()
    elif operation in {"snp", "indel"}:
        parallel = getattr(params, "parallel", None)
        kwargs.update(parallel=threads > 1 if parallel is None else parallel)
        if paths and path and path.suffix.casefold() == ".bam":
            kwargs["alignment_header"] = read_header(path, "bam")
        kwargs["reference"] = reference
    elif operation in {"to-bam", "to-cram"}:
        kwargs["reference"] = reference
    elif isinstance(params, VcfGatkParams):
        if params.gpu or (params.scatter and not reference):
            result["uncertainty"].append(
                "GATK's GPU or unresolved scatter plan is not sized."
            )
            return None
        if params.scatter and reference is not None:
            from wgsextract_cli.commands.call.gatk_scatter import scatter_intervals

            kwargs["gatk_workers"] = len(
                scatter_intervals(reference, region, str(threads))
            )
        kwargs.update(reference=reference, gatk_staging_dir=temp)
    elif isinstance(params, VcfDeepvariantParams):
        sized = _deepvariant(result, params, path, reference, threads, kwargs)
        if sized is None:
            return None
        unknown_memory = not sized
        # CRAM compatibility staging is not covered by the stat-only plan.
        temp = outdir
        if _region_file(region):
            region = None
    memory = "512M"  # Used only for alignment estimates with an unresolved engine.
    if operation == "sort" and path is not None:
        memory_arg = getattr(params, "memory", None)
        _, requested = get_resource_defaults(threads, memory_arg)
        memory = coordinate_sort_memory(
            str(threads),
            requested,
            memory_arg=memory_arg,
            input_bytes=path.stat().st_size,
            log=False,
        )
    if not paths:
        return None
    plan = estimate_resources(
        operation, input_paths=paths, output_dir=outdir, temp_dir=temp,
        threads=str(threads), region=region, memory=memory,
        reference_evidence=getattr(params, "reference_evidence", None) == "gvcf",
        **kwargs,
    )  # fmt: skip
    if unknown_memory:
        return replace(
            plan, resources=tuple(r for r in plan.resources if r.resource != "memory")
        )
    return plan


def _region_file(region: str | None) -> bool:
    return bool(
        region
        and any(
            Path(part).is_absolute()
            or part.lower().endswith((".bed", ".bed.gz", ".bedpe", ".bedpe.gz"))
            for part in region_items(region, commas=False, files=False)
        )
    )


def _deepvariant(
    result: Estimate,
    params: VcfDeepvariantParams,
    path: Path | None,
    reference: str | None,
    threads: int,
    kwargs: dict[str, Any],
) -> bool | None:
    from wgsextract_cli.commands.call.deepvariant_pipeline.models import _model_type
    from wgsextract_cli.core import native_deepvariant

    if params.gpu or native_deepvariant.installed():
        result["uncertainty"].append(
            "DeepVariant GPU/native backend selection and its staging are not sized."
        )
        return None
    if params.batch_size is not None and params.batch_size < 1:
        raise UsageError("DeepVariant --batch-size must be positive.")
    result["uncertainty"].append(
        "DeepVariant uses the upstream CPU planner; library, container and staging checks run at submission."
    )
    if params.checkpoint:
        result["uncertainty"].append("Custom checkpoint RAM is not modeled.")
    model = _model_type(params)
    if params.batch_size is not None:
        kwargs["inference_batch_size"] = params.batch_size
    kwargs.update(reference=reference, deepvariant_model=model)
    lengths = read_fai_lengths(reference) if reference else {}
    regions = (
        None
        if _region_file(params.region)
        else dv_calling_regions(lengths, params.region)
    )
    if (
        model != "WES"
        and regions
        and (params.model_type or params.ont or params.pacbio)
    ):
        caller = "deepvariant-ont" if model == "ONT_R104" else "deepvariant"
        _duration(
            result, calling_hours(caller, sum(e - s for _, s, e in regions), threads)
        )
    if path is not None and path.suffix.casefold() == ".cram":
        result["uncertainty"].append(
            "Possible CRAM compatibility copies are not sized."
        )
    if _region_file(params.region):
        result["uncertainty"].append(
            "DeepVariant region-file selections are not read during preflight."
        )
    return not params.checkpoint and (model == "WES" or bool(regions))


def _multi_call(
    result: Estimate,
    params: CallAllParams,
    path: Path,
    outdir: str,
    temp: str | None,
    reference: str | None,
    threads: int,
    guard: PathGuard,
) -> None:
    from wgsextract_cli.commands.call.all import _step_params

    types = call_types(params.types)
    small = [kind for kind in types if kind in {"snp", "indel"}]
    gvcf = params.reference_evidence == "gvcf"
    planned = small[:1] if gvcf else small
    result["steps"] = [
        "Call SNPs and indels as a gVCF"
        if gvcf and planned and kind == planned[0]
        else _SMALL_STEPS[kind][0]
        if kind in small
        else _STEPS[f"call/{kind}"][0]
        for kind in types
        if not (gvcf and kind in small and kind not in planned)
    ]
    if params.merge:
        result["steps"].append("Merge variant outputs")
    plans: list[PreflightEstimate] = []
    durations = []
    for kind in planned:
        operation: Operation = "snp" if kind == "snp" else "indel"
        step = _step_params(params, kind, gvcf=gvcf)
        plan = _single(
            result, operation, step, {}, path, {}, outdir, temp, reference, threads
        )
        if plan:
            plans.append(plan)
        durations.append(_small_call_hours(kind, step, threads))
    _publish(result, plans, guard)
    if gvcf and planned:
        result["uncertainty"].append(
            "The gVCF-only disk bound also allows for the ordinary variant output of the shared caller."
        )
    if params.merge or set(types) - set(small):
        _partial_disk(result)
        result["memory_bytes"] = result["temp_bytes"] = result["output_bytes"] = None
        result["uncertainty"].append("Merging and SV/CNV calling are not sized.")
    elif not gvcf and all(hours is not None for hours in durations):
        _duration(
            result, sum(hours for hours in durations if hours is not None), legacy=True
        )


def _clair3(
    result: Estimate,
    params: VcfClair3Params,
    path: Path,
    outdir: str,
    temp: str | None,
    reference: str | None,
    threads: int,
    guard: PathGuard,
) -> None:
    from wgsextract_cli.commands.call.clair3 import _MAJOR_CONTIGS

    result["memory_bytes"] = CLAIR3_MEMORY
    if not reference:
        return
    lengths = read_fai_lengths(reference)
    if not lengths:
        return
    if params.region and not all(
        item in lengths
        for item in region_items(params.region, commas=True, files=False)
    ):
        try:
            intervals = selected_intervals(
                params.region, lengths, commas=True, files=False
            )
        except ValueError:
            result["uncertainty"].append("Clair3 region files are not sized.")
            return
        bases = sum(
            end - start for ranges in intervals.values() for start, end in ranges
        )
    else:
        selected = (
            set(region_items(params.region, commas=True, files=False))
            if params.region
            else _MAJOR_CONTIGS
        )
        bases = sum(n for contig, n in lengths.items() if contig in selected)
    if bases:
        gvcf = params.reference_evidence == "gvcf"
        _publish(
            result,
            [estimate_clair3(temp or outdir, bases, gpu=params.gpu, gvcf=gvcf)],
            guard,
        )
        _duration(result, clair3_hours(bases, threads, gpu=params.gpu, gvcf=gvcf))
        result["uncertainty"].append(
            "Clair3 sizes the selected reference span, not observed depth or CRAM copies; "
            "published output size is not modeled."
        )
        compressed_reference = reference.casefold().endswith((".gz", ".bgz", ".bgzf"))
        if compressed_reference:
            result["uncertainty"].append(
                "Clair3 may expand the compressed reference in scratch."
            )
        _partial_disk(
            result,
            temp_unknown=path.suffix.casefold() == ".cram" or compressed_reference,
        )


def _imputation(
    result: Estimate, params: CallImputeParams, threads: int, guard: PathGuard
) -> None:
    from wgsextract_cli.commands.call.imputation import (
        chunk_memory,
        glimpse_memory_budget,
    )
    from wgsextract_cli.core import imputation_panel as panel

    reads = params.input is not None
    library = (
        reference_library_of(params.ref)
        if params.ref and guard.allows(params.ref)
        else None
    )
    bases: int | None = None
    chunks: list[int] = []
    try:
        chroms = (
            panel.chromosomes(params.chromosomes)
            if params.chromosomes
            else panel.installed_chromosomes(library)
        )
        if not chroms:
            raise ValueError("No imputation panel is installed.")
        lengths = []
        for chrom in chroms:
            item = panel.require(chrom, library, None)
            if not guard.allows(item.panel):
                raise ValueError("Panel is outside the server's readable folders.")
            header = read_header(item.panel, "vcf") or ""
            lengths.append(header_lengths(header)[chrom])
            if reads:
                for _, _, binary in item.chunks:
                    if not guard.allows(binary) or not binary.is_file():
                        raise ValueError("An imputation chunk is unavailable.")
                    chunks.append(chunk_memory(binary))
        bases = sum(lengths)
    except (OSError, ValueError, KeyError, TypeError, IndexError, WGSExtractError):
        bases = None
        chunks.clear()
        result["diagnostics"].append(
            {"code": "imputation_panel_unavailable", "field": "ref",
             "severity": "error", "message": "The selected imputation panels are not fully available."}
        )  # fmt: skip
        result["ready"] = False
    if not reads or chunks:
        plan = estimate_imputation(
            reads=reads, threads=threads, bases=bases, chunk_memory=chunks,
            memory_budget=glimpse_memory_budget(params.memory, threads) if reads else None,
        )  # fmt: skip
        _publish(result, [plan], guard)
        _duration(result, plan.hours)

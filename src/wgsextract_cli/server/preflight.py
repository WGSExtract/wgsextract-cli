"""Local, job-free readiness checks and bounded resource estimates."""

from __future__ import annotations

import os
import platform
import shutil
import stat
import subprocess
from functools import cache
from pathlib import Path
from typing import Any, Literal

from wgsextract_cli.api._params import param_fields
from wgsextract_cli.core.alignment.memory import total_memory
from wgsextract_cli.core.alignment.profiles import resolve_alignment_output
from wgsextract_cli.core.alignment.samtools_commands import alignment_index_candidates
from wgsextract_cli.core.config import typed_settings
from wgsextract_cli.core.resource_estimates import estimate_resources
from wgsextract_cli.core.temp_directory import configured_temp_directory
from wgsextract_cli.core.utils import UsageError

from .job_paths import output_folder, require_output_folder
from .operations import PathGuard, RequestError, expand_paths, find, params_from_json
from .transport import Capabilities, Diagnostic, Estimate

# These are inputs in the named operations, not outputs or installation targets.
_INPUTS = frozenset(
    {
        "input",
        "inputs",
        "r1",
        "r2",
        "ref",
        "input_ref",
        "vcf_input",
        "vcf_inputs",
        "proband",
        "mother",
        "father",
    }
)
_ALIGNMENT_INDEX_OPS = frozenset(
    {"info/coverage-sample", "extract/custom", "vcf/snp", "vcf/indel"}
)


def openapi_path(success: dict[str, Any], errors: dict[str, Any]) -> dict[str, Any]:
    return {
        "post": {
            "operationId": "estimate_operation",
            "summary": "Check operation inputs and estimate resources without starting a job",
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "properties": {
                                "op": {"type": "string"},
                                "params": {"type": "object"},
                            },
                            "required": ["op", "params"],
                            "additionalProperties": False,
                        }
                    }
                },
            },
            "responses": {"200": success, **errors},
        }
    }


@cache
def capabilities() -> Capabilities:
    try:
        memory = total_memory()
    except (OSError, ValueError):
        memory = None
    process_cpu_count = getattr(os, "process_cpu_count", os.cpu_count)
    return {
        "architecture": platform.machine() or None,
        "logical_cpus": process_cpu_count(),
        "memory_bytes": memory,
        "gpu": _gpu(),
    }


def _gpu() -> str | None:
    smi = shutil.which("nvidia-smi")
    if smi:
        try:
            result = subprocess.run(
                [smi, "--query-gpu=index", "--format=csv,noheader"],
                check=True,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=2,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if any(line.strip().isdigit() for line in result.stdout.splitlines()):
            return "NVIDIA"
    return None


def estimate(
    payload: object, guard: PathGuard, *, default_outdir: str | None
) -> Estimate:
    if not isinstance(payload, dict) or set(payload) != {"op", "params"}:
        raise RequestError(400, "usage", "Expected an object with 'op' and 'params'.")
    name = payload["op"]
    if not isinstance(name, str) or name != name.strip("/"):
        raise RequestError(400, "usage", "'op' must be an operation ID.")
    op = find(name)
    params = guard.check(params_from_json(op, payload["params"]))
    values = expand_paths(op, op.request_values(params))
    require_output_folder(op, values, default_outdir)
    params = params_from_json(op, values)
    try:
        params.preflight()
    except UsageError as error:
        raise RequestError(400, "usage", str(error)) from None
    diagnostics: list[Diagnostic] = []
    checked: dict[str, list[Path]] = {}
    skipped: set[str] = set()
    if params.VCF_INPUT_OVERRIDES_INPUT:
        if values.get("proband"):
            skipped.update(("input", "vcf_input"))
        elif values.get("vcf_input"):
            skipped.add("input")
        elif not values.get("input"):
            diagnostics.append(
                _diagnostic("missing_input", "vcf_input", "Choose an input VCF.")
            )
    for field in param_fields(type(params)):
        if field.name not in _INPUTS or not field.spec.path or field.name in skipped:
            continue
        value = getattr(params, field.name)
        paths = value if isinstance(value, tuple) else (value,)
        for path in paths:
            if not isinstance(path, Path):
                continue
            try:
                mode = path.stat().st_mode
            except OSError:
                code = (
                    "missing_reference"
                    if field.name in {"ref", "input_ref"}
                    else "input_unavailable"
                )
                diagnostics.append(
                    _diagnostic(
                        code, field.name, "Choose an existing, accessible path."
                    )
                )
                continue
            if (stat.S_ISDIR(mode) and field.spec.path != "file") or (
                stat.S_ISREG(mode) and field.spec.path != "directory"
            ):
                checked.setdefault(field.name, []).append(path)
            else:
                diagnostics.append(
                    _diagnostic(
                        "wrong_input_type",
                        field.name,
                        "Choose a regular file or the requested folder type.",
                    )
                )
    result: Estimate = {
        "ready": not diagnostics,
        "diagnostics": diagnostics,
        "steps": [],
        "memory_bytes": None,
        "output_bytes": None,
        "temp_bytes": None,
        "download_bytes": None,
        "uncertainty": [
            "Unreported values are unknown. This check does not run the operation."
        ],
    }
    inputs = checked.get("input", [])
    if inputs and name in _ALIGNMENT_INDEX_OPS:
        path = inputs[0]
        if path.suffix.lower() in {".bam", ".cram"} and not any(
            guard.refusal(str(candidate)) is None and candidate.is_file()
            for candidate in alignment_index_candidates(path)
        ):
            diagnostics.append(
                {
                    **_diagnostic(
                        "alignment_index_not_found",
                        "input",
                        "No readable alignment index was found alongside the file.",
                    ),
                    "severity": "warning",
                    "repair_op": "bam/index",
                }
            )
    if result["ready"]:
        try:
            _plan(
                result, name, checked, values, output_folder(op, values, default_outdir)
            )
        except UsageError as error:
            raise RequestError(400, "usage", str(error)) from None
    return result


def _diagnostic(code: str, field: str, message: str) -> Diagnostic:
    return {"code": code, "field": field, "message": message, "severity": "error"}


def _plan(
    result: Estimate,
    name: str,
    checked: dict[str, list[Path]],
    params: dict[str, Any],
    outdir: str,
) -> None:
    estimate_name: Literal["sort", "align", "realign"]
    if name == "bam/sort":
        estimate_name = "sort"
        paths = checked.get("input", [])
        result["steps"] = ["Sort reads", "Write sorted alignment", "Index alignment"]
    elif name in {"align", "realign"}:
        estimate_name = "align" if name == "align" else "realign"
        paths = checked.get("r1", []) + checked.get("r2", [])
        if not paths and name == "realign":
            paths = checked.get("input", [])
            result["steps"] = ["Prepare reads"]
        result["steps"].extend(["Align reads", "Sort alignment", "Index alignment"])
    else:
        return
    if not paths or not outdir:
        return
    threads = params.get("threads")
    memory = params.get("memory")
    if name == "bam/sort":
        format_ = paths[0].suffix.removeprefix(".").upper()
    else:
        format_, _ = resolve_alignment_output(
            params.get("format"),
            params.get("output_profile"),
            typed_settings().output_profile,
        )
    try:
        plan = estimate_resources(
            estimate_name,
            input_paths=[str(path) for path in paths],
            output_dir=outdir,
            temp_dir=configured_temp_directory(),
            output_format=format_,
            threads=str(threads or 1),
            memory=str(memory or "512M"),
        )
    except (OSError, ValueError, OverflowError):
        return
    for resource in plan.resources:
        if (
            estimate_name == "sort"
            and resource.resource == "memory"
            and threads is not None
            and memory is not None
        ):
            result["memory_bytes"] = resource.estimated_bytes
        if (
            estimate_name == "sort"
            and resource.resource == "disk"
            and resource.status == "LOW"
        ):
            result["diagnostics"].append(
                {
                    "code": "estimated_disk_shortfall",
                    "field": "outdir",
                    "message": "Sorting may need more free space on the output or temporary volume.",
                    "severity": "warning",
                }
            )
    components = [
        resource.components
        for resource in plan.resources
        if resource.resource == "disk"
    ]
    output = sum(item.get("output", 0) + item.get("indexes", 0) for item in components)
    temporary = sum(item.get("temporary", 0) for item in components)
    result["output_bytes"] = output or None
    result["temp_bytes"] = temporary or None
    if estimate_name == "sort":
        result["uncertainty"].extend(plan.notes)
    else:
        result["uncertainty"].append(
            "Alignment disk estimates use input size. Read preparation, engine selection, reference indexes, and memory are not included."
        )

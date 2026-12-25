"""Local, job-free readiness checks and bounded resource estimates."""

from __future__ import annotations

import os
import platform
import shutil
import stat
import subprocess
from argparse import Namespace
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any, Protocol

from wgsextract_cli.api._params import effective_path_kind, param_fields
from wgsextract_cli.commands._readiness_tools import command_tools
from wgsextract_cli.core import execution_context, read_scope
from wgsextract_cli.core.alignment.memory import total_memory
from wgsextract_cli.core.alignment.publication import alignment_unindex_candidates
from wgsextract_cli.core.online_only import local_reads_only
from wgsextract_cli.core.optional_tools import install_environment, missing_tools
from wgsextract_cli.core.paths import is_cloud_offline, online_only_message
from wgsextract_cli.core.process_registry import launch_program
from wgsextract_cli.core.utils import UsageError, WGSExtractError
from wgsextract_cli.core.variant_index_paths import variant_index_candidates
from wgsextract_cli.core.working_copies import working_copy_options, working_copy_policy

from .download_jobs import is_download
from .job_origin import ORIGIN_HEADER
from .job_paths import Submission, skips_reference_input
from .library_variant_facts import VariantVerdicts
from .online_only_approval import reference_names, reference_unconfirmed_message
from .operation_specs import find_spec as find
from .path_guard import Operation, PathGuard, RequestError
from .preflight_analysis_data import Asset
from .preflight_callers import CALLER_OPERATIONS, caller_diagnostics
from .preflight_downloads import estimate_downloads
from .preflight_readiness import check_inputs, diagnostic, has_relatedness_pair
from .preflight_resources import plan_resources
from .repair_hints import repair_hint
from .transport import Capabilities, Diagnostic, Estimate, JobOrigin

# These are inputs in the named operations, not outputs or installation targets.
_INPUTS = frozenset(
    {
        "input",
        "input2",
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
        "ann_vcf",
        "extra_vcf",
    }
)


def openapi_path(success: dict[str, Any], errors: dict[str, Any]) -> dict[str, Any]:
    return {
        "post": {
            "operationId": "estimate_operation",
            "summary": "Check operation inputs and estimate resources without starting a job",
            "parameters": [
                {
                    "name": "X-WGSE-Job-ID",
                    "in": "header",
                    "description": "The planned job's lowercase UUIDv4; with a local guided or batch origin, estimates the same isolated output directory as launch.",
                    "schema": {"type": "string", "format": "uuid"},
                },
                ORIGIN_HEADER,
                {
                    "name": "check_dependencies",
                    "in": "query",
                    "description": "Include missing optional tools as blocking diagnostics.",
                    "schema": {"type": "string", "enum": ["1"]},
                },
                {
                    "name": "caller_checks",
                    "in": "query",
                    "description": "Run the offline compatibility and tool checks used by variant caller batches.",
                    "schema": {"type": "string", "enum": ["1"]},
                },
            ],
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
            result = launch_program(
                subprocess.run,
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


@dataclass
class SubmissionInspection:
    diagnostics: list[Diagnostic]
    checked: dict[str, list[Path]]
    prerequisites: set[Asset]
    retains_combined_kit: bool | None


@local_reads_only()
def inspect_submission(
    name: str,
    submission: Submission,
    guard: PathGuard,
    *,
    variant_verdicts: VariantVerdicts | None = None,
    sorted_vcf_stamps: Mapping[str, object] | None = None,
    check_dependencies: bool = False,
    caller_checks: bool = False,
) -> SubmissionInspection:
    params, values = submission.params, submission.values
    diagnostics = [submission.diagnostic] if submission.diagnostic else []
    checked: dict[str, list[Path]] = {}
    skipped: set[str] = set()
    if (
        submission.diagnostic
        and submission.diagnostic["severity"] == "error"
        and submission.diagnostic["field"] == "input"
    ):
        skipped.add("input")
    if skips_reference_input(name, params, values):
        skipped.add("ref")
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
        path_kind = effective_path_kind(name, field, params)
        if field.name not in _INPUTS or not path_kind or field.name in skipped:
            continue
        value = getattr(params, field.name)
        paths = value if isinstance(value, tuple) else (value,)
        for path in paths:
            if not isinstance(path, Path) or not guard.allows(path):
                continue
            try:
                info = path.stat()
                mode = info.st_mode
            except OSError:
                code = (
                    "reference_missing"
                    if field.name in {"ref", "input_ref"}
                    else "input_unavailable"
                )
                diagnostics.append(
                    diagnostic(
                        code,
                        field.name,
                        "Choose an existing, accessible path.",
                        severity="error",
                        path=path,
                        repair=repair_hint("ref/list", path)
                        if code == "reference_missing"
                        else None,
                    )
                )
                continue
            if is_cloud_offline(info):
                diagnostics.append(
                    diagnostic(
                        "input_online_only",
                        field.name,
                        online_only_message(path),
                        severity="warning",
                        path=path,
                    )
                )
                continue
            if (stat.S_ISDIR(mode) and path_kind != "file") or (
                stat.S_ISREG(mode) and path_kind != "directory"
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
    prerequisites: set[Asset] = set()
    readiness = check_inputs(
        name,
        params,
        values,
        checked,
        guard,
        prerequisites,
        variant_verdicts,
        sorted_vcf_stamps,
    )
    diagnostics.extend(readiness.diagnostics)
    deduped: list[Diagnostic] = []
    seen_online_only: set[str] = set()
    for item in diagnostics:
        if item["code"] == "input_online_only" and (raw_path := item.get("path")):
            key = execution_context.online_only_key(raw_path)
            if key in seen_online_only:
                continue
            seen_online_only.add(key)
        deduped.append(item)
    diagnostics = deduped
    submission_entries = (
        submission.online_only_fields
        if submission.online_only_fields
        else tuple(("input", path) for path in submission.online_only)
    )
    for field_name, path in submission_entries:
        key = execution_context.online_only_key(path)
        if key in seen_online_only:
            continue
        seen_online_only.add(key)
        diagnostics.append(
            diagnostic(
                "input_online_only",
                field_name,
                online_only_message(path),
                severity="warning",
                path=path,
            )
        )
    for path in submission.online_only:
        key = execution_context.online_only_key(path)
        if key in seen_online_only:
            continue
        seen_online_only.add(key)
        diagnostics.append(
            diagnostic(
                "input_online_only",
                "input",
                online_only_message(path),
                severity="warning",
                path=path,
            )
        )
    for unlisted in submission.unconfirmed_references:
        # Admission refuses this job until it is approved with the digest.
        annotation = unlisted in submission.unconfirmed_annotations
        ref_field = "input_ref" if name == "reads/realign" else "ref"
        diagnostics.append(
            diagnostic(
                "reference_unconfirmed",
                "ann_vcf" if annotation else ref_field,
                reference_unconfirmed_message(unlisted, annotation=annotation),
                severity="warning",
                path=unlisted,
            )
        )
    has_online_only_inputs = any(
        item["code"] == "input_online_only" and item["field"] == "inputs"
        for item in diagnostics
    )
    if (
        name == "ancestry/relate"
        and values.get("require_pair")
        and not has_online_only_inputs
        and not any(item["severity"] == "error" for item in diagnostics)
        and not has_relatedness_pair(checked.get("inputs", []), guard)
    ):
        diagnostics.append(
            _diagnostic(
                "relatedness_needs_pair",
                "inputs",
                "Relatedness comparison needs at least two samples. Choose another input or a joint VCF.",
            )
        )
    if caller_checks and name in CALLER_OPERATIONS:
        diagnostics.extend(caller_diagnostics(params, checked, guard))
    elif (
        check_dependencies
        and not is_download(name, values)
        and not any(item["severity"] == "error" for item in diagnostics)
    ):
        options = Namespace(**params.to_dict(), _command=params.COMMAND)
        if name == "reads/extract" and values.get("region") == "ymt":
            # yfull_diagnostics already checked the T2T realignment mapper
            # inside check_inputs; skip re-sampling the BAM/CRAM here.
            options.t2t = False
        with read_scope.limited_to(guard.allows):
            tools = command_tools(options)
        for tool in missing_tools(options, tools, fresh=True):
            issue = Diagnostic(
                code="tool_missing",
                field="tool",
                message=f"{tool} is not installed.",
                severity="error",
                tool=tool,
            )
            if environment := install_environment(tool):
                issue["environment"] = environment
            diagnostics.append(issue)
    return SubmissionInspection(
        diagnostics, checked, prerequisites, readiness.retains_combined_kit
    )


class SubmissionPreparer(Protocol):
    """Minimal submission adapter required by :func:`estimate`."""

    @property
    def working_copy_overrides(self) -> Mapping[str, Any]: ...

    def prepare_submission(
        self,
        op: Operation,
        raw: object,
        guard: PathGuard | None,
        *,
        rerun: bool = False,
        allow_online_only: bool = False,
        job_id: str | None = None,
        origin: JobOrigin | None = None,
        batch_job_id: str | None = None,
    ) -> Submission: ...


@local_reads_only()
def estimate(
    payload: object,
    guard: PathGuard,
    manager: SubmissionPreparer,
    *,
    rerun: bool = False,
    variant_verdicts: VariantVerdicts | None = None,
    sorted_vcf_stamps: Mapping[str, object] | None = None,
    check_dependencies: bool = False,
    caller_checks: bool = False,
    job_id: str | None = None,
    origin: JobOrigin | None = None,
) -> Estimate:
    if not isinstance(payload, dict) or set(payload) != {"op", "params"}:
        raise RequestError(400, "usage", "Expected an object with 'op' and 'params'.")
    name = payload["op"]
    if not isinstance(name, str) or name != name.strip("/"):
        raise RequestError(400, "usage", "'op' must be an operation ID.")
    submission = manager.prepare_submission(
        find(name),
        payload["params"],
        guard,
        rerun=rerun,
        job_id=job_id,
        origin=origin,
    )
    inspection = inspect_submission(
        name,
        submission,
        guard,
        variant_verdicts=variant_verdicts,
        sorted_vcf_stamps=sorted_vcf_stamps,
        check_dependencies=check_dependencies,
        caller_checks=caller_checks,
    )
    diagnostics = inspection.diagnostics
    checked, prerequisites = inspection.checked, inspection.prerequisites
    params, values = submission.params, submission.values
    installer = is_download(name, values)
    with working_copy_options(**manager.working_copy_overrides):
        working_copy_mode = working_copy_policy().working_copies
    result: Estimate = {
        "ready": not any(item["severity"] == "error" for item in diagnostics),
        "params": values,
        "working_copy_mode": working_copy_mode,
        "diagnostics": diagnostics,
        "steps": [],
        "memory_bytes": None,
        "output_bytes": None,
        "temp_bytes": None,
        "download_bytes": None,
        "disk": None,
        "threads": None,
        "wall_time_class": None,
        "unknown": [],
        "uncertainty": [
            "Unreported values are unknown. This check does not run the operation."
        ],
    }
    if inspection.retains_combined_kit is not None:
        result["retains_combined_kit"] = inspection.retains_combined_kit
    if digest := submission.online_only_digest:
        result["online_only_digest"] = digest
        result["online_only_references"] = reference_names(
            submission.unconfirmed_references
        )
    if result["ready"]:
        if targets := _removal_targets(name, checked):
            result["removal_targets"] = targets
        try:
            plan_resources(
                result,
                name,
                checked,
                params,
                values,
                submission.outdir,
                guard,
            )
        except UsageError as error:
            raise RequestError(400, "usage", str(error)) from None
        except (OSError, ValueError, OverflowError, WGSExtractError):
            result["uncertainty"].append(
                "Local planning metadata could not be resolved."
            )
    if installer or prerequisites:
        result["download_bytes"] = estimate_downloads(
            params, guard, prerequisites, installer=installer
        )
        if result["download_bytes"]:
            result["uncertainty"].append(
                "Download sizes describe the identified public files for one attempt. "
                "Retries, cached partials and upstream changes can affect the transfer."
            )
    for dimension in (
        "disk",
        "memory_bytes",
        "output_bytes",
        "temp_bytes",
        "download_bytes",
        "threads",
        "wall_time_class",
    ):
        if result[dimension] is None or (
            dimension == "disk"
            and any(row["estimated_bytes"] is None for row in result["disk"] or ())
        ):
            result["unknown"].append(dimension)
    return result


def _removal_targets(name: str, checked: dict[str, list[Path]]) -> list[str]:
    if name == "reads/unindex" and (sources := checked.get("input")):
        return [path.name for path in alignment_unindex_candidates(sources[0])]
    if name == "vcf/unindex" and (
        sources := checked.get("vcf_input") or checked.get("input")
    ):
        return [path.name for path in variant_index_candidates(sources[0])]
    return []


def _diagnostic(code: str, field: str, message: str) -> Diagnostic:
    return {"code": code, "field": field, "message": message, "severity": "error"}

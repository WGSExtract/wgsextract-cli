"""Bounded JSON stdin/stdout domain-preflight helper for ``wgsextractd``.

Invoked as ``python -m wgsextract_cli.server.plan_helper`` by the Go daemon's
``PythonPreflightEvaluator`` to delegate bioinformatics operation cataloging,
resource estimation, submission preflight, and read-only lookups without
instantiating ``JobManager`` or touching ``owner.guard``.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, BinaryIO, TextIO, TypedDict, cast

from wgsextract_cli.api._network import DownloadParams
from wgsextract_cli.api._params import Params
from wgsextract_cli.api._runtime import use_config
from wgsextract_cli.core import read_scope
from wgsextract_cli.core.config import scoped_config, settings
from wgsextract_cli.core.dataless_io import without_dataless_materialization
from wgsextract_cli.core.folder_scope import is_network_path
from wgsextract_cli.core.network_options import NETWORK_MODES
from wgsextract_cli.core.online_only import local_reads_only
from wgsextract_cli.core.paths import is_cloud_offline_path
from wgsextract_cli.core.ref_library.assets import configured_reference_library
from wgsextract_cli.core.result_files import (
    _FINGERPRINT_BLOCK,
    FINGERPRINT_PREFIX,
    FULL_FINGERPRINT_LIMIT,
)
from wgsextract_cli.core.working_copies import WorkingCopyOverrides

from . import (
    analysis_downloads,
    coverage_results,
    download_jobs,
    job_paths,
    job_record,
    job_rerun_plan,
    library_lineage,
    library_scan_helper,
    library_variant_facts,
    online_only_approval,
    preflight,
    queries,
    reference_resources,
    working_copies,
)
from .lookup_inputs import ManifestInputs, ReportInputs, VariantInputs
from .operation_specs import find_spec as find
from .operation_specs import spec_operations as operations
from .path_guard import (
    REFERENCE_REMOVAL,
    Operation,
    PathGuard,
    RequestError,
    params_from_json,
)
from .preflight_callers import CALLER_OPERATIONS
from .queries import QUERIES
from .transport import CoverageOutcome, JobOrigin, Status
from .transport import Job as JobView

# Bounds a single preflight request read from stdin (characters and UTF-8 bytes).
MAX_REQUEST_BYTES = 4 * 1024 * 1024

_BATCH_OPERATIONS = ("lineage/mt", "lineage/y", "microarray/make")
_BATCH_MAX_JOBS = 128
_REDIRECTABLE = frozenset(
    {"reads/align", "reads/realign", "reads/sort", "microarray/make"}
)
_RESET = frozenset(
    {
        "network",
        "download",
        "allow_large_download",
        "force",
        "restart",
        "force_steps",
        "force_extract",
        "no_preflight",
        "no_gpu_memory_check",
    }
)


def _batch_usage() -> RequestError:
    return RequestError(400, "usage", "Choose an analysis and 1–128 distinct jobs.")


def _check_alternate_destination(
    guard: PathGuard, original: str, requested: str
) -> str:
    original = os.path.expanduser(original)
    guard.check_path("original outdir", original)
    guard.check_path("outdir", requested)
    destination = os.path.realpath(os.path.expanduser(requested))
    guard.check_path("outdir", destination)
    same = job_paths.folder_key(original) == os.path.normcase(destination)
    if not same:
        try:
            same = os.path.samefile(original, destination)
        except FileNotFoundError:
            pass
        except OSError:
            raise RequestError(
                409, "output_folder_unavailable", "Couldn’t compare the output folders."
            ) from None
    if same:
        raise RequestError(
            409, "same_output_folder", "Choose a different output folder."
        )
    try:
        occupied = next(Path(destination).iterdir(), None) is not None
    except FileNotFoundError:
        occupied = False
    except OSError:
        raise RequestError(
            409, "output_folder_unavailable", "Couldn’t open the output folder."
        ) from None
    if occupied:
        raise RequestError(
            409, "output_folder_not_empty", "Choose an empty or new output folder."
        )
    return destination


class OnlineOnlyErrorPayload(TypedDict):
    files: list[str]
    references: list[str]
    digest: str


class ErrorPayload(TypedDict, total=False):
    status: int
    code: str
    message: str
    online_only: OnlineOnlyErrorPayload


class SuccessResponse(TypedDict):
    ok: bool
    data: Any


class ErrorResponse(TypedDict):
    ok: bool
    error: ErrorPayload


HelperResponse = SuccessResponse | ErrorResponse


@dataclass(frozen=True)
class PreflightContext:
    """Authorization and path-scope settings passed from ``wgsextractd``."""

    allowed: list[str] | None = None
    allow_destructive: bool = False
    allow_reference_removal: bool = False
    config_path: str | None = None
    workspace_dir: str | None = None
    default_outdir: str | None = None
    catalog_root: Path | None = None
    jobs_dir: str | None = None
    network: str | None = None
    allow_large_download: bool = False
    working_copy_overrides: dict[str, Any] | None = None
    local: bool = False
    expected_identity: queries.ArtifactIdentity | None = None
    variant_verdicts_path: str | None = None


_SINGLE_BATCH_ANALYSES = frozenset({"ancestry/admixture", "qc/coverage", "inspect"})


class _EstimateAdapter:
    """Minimal submission adapter for ``preflight.estimate()`` without ``JobManager``."""

    def __init__(self, ctx: PreflightContext) -> None:
        self._ctx = ctx
        self.working_copy_overrides: dict[str, Any] = dict(
            ctx.working_copy_overrides or {}
        )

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
    ) -> job_paths.Submission:
        origin_surface = origin["surface"] if origin else None
        return job_paths.prepare_submission(
            op,
            raw,
            guard,
            allowed=self._ctx.allowed,
            network=self._ctx.network,
            allow_large_download=self._ctx.allow_large_download,
            rerun=rerun,
            default_outdir=self._ctx.default_outdir,
            allow_online_only=allow_online_only,
            guided_job_id=job_id if origin_surface in {"guided", "person"} else None,
            batch_job_id=batch_job_id
            or (
                job_id
                if origin_surface == "batch"
                and (
                    op.name in _SINGLE_BATCH_ANALYSES
                    or op.name in job_paths.DURABLE_BATCH_ANALYSES
                    or op.name in CALLER_OPERATIONS
                )
                else None
            ),
            isolated_job_id=job_id,
        )


def _optional_str(mapping: Mapping[str, Any], key: str) -> str | None:
    value = mapping.get(key)
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise RequestError(400, "usage", f"{key!r} must be a string.")
    return value


def _validate_allowed_roots(roots: list[str]) -> list[str]:
    validated: list[str] = []
    for root in roots:
        if not isinstance(root, str):
            raise RequestError(
                400, "usage", "Allowed folders must be local path strings."
            )
        if "\0" in root or is_network_path(root):
            raise RequestError(
                400,
                "usage",
                "Allowed folders must be local paths, not network or device paths.",
            )
        expanded = os.path.expanduser(root)
        if "\0" in expanded or is_network_path(expanded):
            raise RequestError(
                400,
                "usage",
                "Allowed folders must be local paths, not network or device paths.",
            )
        validated.append(root)
    return validated


def _parse_expected_identity(raw: object) -> queries.ArtifactIdentity | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise RequestError(400, "usage", "'expected_identity' must be a JSON object.")
    parsed: dict[str, int] = {}
    for key in ("dev", "ino", "size", "mtime_ns"):
        val = raw.get(key)
        if not isinstance(val, int) or isinstance(val, bool):
            raise RequestError(
                400, "usage", f"'expected_identity.{key}' must be an integer."
            )
        parsed[key] = val
    if parsed["size"] < 0:
        raise RequestError(
            400, "usage", "'expected_identity.size' must be nonnegative."
        )
    return queries.ArtifactIdentity(
        dev=parsed["dev"],
        ino=parsed["ino"],
        size=parsed["size"],
        mtime_ns=parsed["mtime_ns"],
    )


def parse_context(raw: object) -> PreflightContext:
    """Parse and validate the ``context`` object from a preflight request."""
    if raw is None:
        return PreflightContext()
    if not isinstance(raw, Mapping):
        raise RequestError(400, "usage", "'context' must be a JSON object.")

    raw_allowed = raw.get("allowed")
    allowed: list[str] | None
    if raw_allowed is None:
        allowed = None
    elif isinstance(raw_allowed, list):
        allowed = _validate_allowed_roots(raw_allowed)
    else:
        raise RequestError(
            400, "usage", "'allowed' must be a list of local folder paths or null."
        )

    raw_overrides = raw.get("working_copy_overrides")
    if raw_overrides is None:
        overrides: dict[str, Any] = {}
    elif isinstance(raw_overrides, Mapping):
        overrides = dict(raw_overrides)
    else:
        raise RequestError(
            400, "usage", "'working_copy_overrides' must be a JSON object."
        )

    catalog_root_raw = _optional_str(raw, "catalog_root")
    expected_identity = _parse_expected_identity(raw.get("expected_identity"))
    return PreflightContext(
        allowed=allowed,
        allow_destructive=bool(raw.get("allow_destructive")),
        allow_reference_removal=bool(raw.get("allow_reference_removal")),
        config_path=_optional_str(raw, "config_path"),
        workspace_dir=_optional_str(raw, "workspace_dir"),
        default_outdir=_optional_str(raw, "default_outdir"),
        catalog_root=Path(catalog_root_raw) if catalog_root_raw else None,
        jobs_dir=_optional_str(raw, "jobs_dir"),
        network=_optional_str(raw, "network"),
        allow_large_download=bool(raw.get("allow_large_download")),
        working_copy_overrides=overrides,
        local=bool(raw.get("local")),
        expected_identity=expected_identity,
        variant_verdicts_path=_optional_str(raw, "variant_verdicts_path"),
    )


def _make_guard(ctx: PreflightContext) -> PathGuard | None:
    if ctx.allowed is None:
        return None
    return PathGuard(
        ctx.allowed,
        allow_destructive=ctx.allow_destructive,
        allow_reference_removal=ctx.allow_reference_removal,
        catalog_root=ctx.catalog_root,
    )


def _fail_closed_guard(ctx: PreflightContext) -> PathGuard:
    """Return a PathGuard, failing closed with ``allowed=[]`` when unrestricted."""
    guard = _make_guard(ctx)
    if guard is not None:
        return guard
    return PathGuard(
        [],
        allow_destructive=ctx.allow_destructive,
        allow_reference_removal=ctx.allow_reference_removal,
        catalog_root=ctx.catalog_root,
    )


def _check_destructive_independent(params: Params, ctx: PreflightContext) -> None:
    """Enforce destructive-operation authorization even when ``allowed`` is ``None``."""
    op_name = params.COMMAND.replace(" ", "/")
    if params.deletes_data() and not (
        ctx.allow_destructive
        or (ctx.allow_reference_removal and op_name == REFERENCE_REMOVAL)
    ):
        raise RequestError(
            403,
            "destructive",
            f"{params.COMMAND} would delete data; the server does that only "
            "when started with serve --allow-destructive.",
        )
    if (
        op_name == REFERENCE_REMOVAL
        and not ctx.allow_destructive
        and not getattr(params, "expected", None)
    ):
        raise RequestError(
            400, "usage", "Confirm the current catalog entry with its removal token."
        )


def _object_field(req: Mapping[str, Any], key: str) -> dict[str, Any]:
    raw = req.get(key)
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise RequestError(400, "usage", f"{key!r} must be a JSON object.")
    return dict(raw)


def _handle_list_ops() -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for op in operations().values():
        desc = (
            f"{op.summary} ("
            + (
                f"`wgsextract {op.command}`"
                if op.params.certification_path()
                else "server-only operation"
            )
            + (
                "; waits for the result)"
                if op.kind == "query"
                else "; starts a background job, follow it with job_status)"
            )
            + " "
            + op.certification.describe()
        )
        items.append(
            {
                "op": op.name,
                "tool_name": op.tool_name,
                "command": op.command,
                "kind": op.kind,
                "summary": op.summary,
                "description": desc,
                "certification": op.certification.level.value,
                "destructive": bool(op.may_delete),
                "deletes": bool(op.deletes),
                "input_schema": op.schema(read_only=False),
                "read_only_schema": op.schema(read_only=True),
            }
        )
    return items


def _handle_describe_op(
    req: Mapping[str, Any], ctx: PreflightContext
) -> dict[str, Any]:
    op = find(str(req.get("op") or ""))
    return dict(op.describe_http(ctx.allow_destructive))


def _handle_estimate(
    req: Mapping[str, Any], ctx: PreflightContext, guard: PathGuard | None
) -> dict[str, Any]:
    est_guard = guard if guard is not None else _fail_closed_guard(ctx)
    payload = {"op": req.get("op"), "params": _object_field(req, "params")}
    adapter = _EstimateAdapter(ctx)
    verdicts = (
        library_variant_facts.VariantVerdicts(Path(ctx.variant_verdicts_path))
        if ctx.variant_verdicts_path
        else None
    )
    job_id = _optional_str(req, "job_id")
    raw_origin = req.get("origin")
    origin_arg = raw_origin if isinstance(raw_origin, Mapping) else None
    result = preflight.estimate(
        payload,
        est_guard,
        adapter,
        rerun=bool(req.get("rerun")),
        check_dependencies=bool(req.get("check_dependencies")),
        caller_checks=bool(req.get("caller_checks")),
        variant_verdicts=verdicts,
        job_id=job_id,
        origin=origin_arg,  # type: ignore[arg-type]
    )
    return dict(result)


def _handle_openapi() -> dict[str, Any]:
    from wgsextract_cli.server.openapi import openapi_document

    return dict(openapi_document())


def _serialize_submission(
    op: Operation,
    original: Params,
    sub: job_paths.Submission,
    ctx: PreflightContext,
    *,
    approved_download_plan: str | None = None,
    isolated_outdir: bool | None = None,
    read_only: bool = False,
    guard: PathGuard | None = None,
) -> dict[str, Any]:
    with (
        read_scope.limited_to(guard.allows)
        if guard is not None
        else contextlib.nullcontext()
    ):
        write_folders = sorted(
            job_paths.write_folders(
                op, sub.values, ctx.default_outdir, read_only=read_only
            )
        )
    kind = (
        "job"
        if op.name == "library/examples"
        and (
            sub.values.get("download")
            or sub.values.get("install")
            or sub.values.get("delete")
        )
        else op.kind
    )
    payload: dict[str, Any] = {
        "op": op.name,
        "kind": kind,
        "params": sub.values,
        "outdir": sub.outdir,
        "write_folders": write_folders,
        "pinned_outputs": [list(pair) for pair in sub.pinned_outputs],
        "diagnostic": sub.diagnostic,
        "online_only_files": [p.name for p in sub.online_only],
        "online_only_keys": [
            online_only_approval.approval_path_key(p) for p in sub.online_only
        ],
        "unconfirmed_references": online_only_approval.reference_names(
            sub.unconfirmed_references
        ),
        "unconfirmed_reference_keys": [
            online_only_approval.approval_path_key(p)
            for p in sub.unconfirmed_references
        ],
        "unconfirmed_annotations": [p.name for p in sub.unconfirmed_annotations],
        "online_only_digest": sub.online_only_digest or "",
        "deletes": bool(original.deletes_data() or sub.params.deletes_data()),
    }
    if sub.isolated_outdir if isolated_outdir is None else isolated_outdir:
        payload["isolated_outdir"] = True
    if approved_download_plan is not None:
        payload["approved_download_plan"] = approved_download_plan
    return payload


def _handle_prepare(
    req: Mapping[str, Any], ctx: PreflightContext, guard: PathGuard | None
) -> dict[str, Any]:
    op = find(str(req.get("op") or ""))
    raw_params = _object_field(req, "params")
    read_only = bool(req.get("read_only"))
    original = params_from_json(op, raw_params, read_only=read_only)
    if guard is None:
        _check_destructive_independent(original, ctx)
    job_id = _optional_str(req, "job_id")
    raw_origin = req.get("origin")
    origin_surface = (
        raw_origin.get("surface") if isinstance(raw_origin, Mapping) else None
    )
    sub = job_paths.prepare_submission(
        op,
        raw_params,
        guard,
        allowed=ctx.allowed,
        network=ctx.network,
        allow_large_download=ctx.allow_large_download,
        rerun=bool(req.get("rerun")),
        default_outdir=ctx.default_outdir,
        allow_online_only=bool(req.get("allow_online_only")),
        read_only=read_only,
        guided_job_id=job_id if origin_surface in {"guided", "person"} else None,
        batch_job_id=(
            job_id
            if origin_surface == "batch"
            and (
                op.name in _SINGLE_BATCH_ANALYSES
                or op.name in job_paths.DURABLE_BATCH_ANALYSES
                or op.name in CALLER_OPERATIONS
            )
            else None
        ),
        isolated_job_id=job_id,
    )
    if guard is None:
        _check_destructive_independent(sub.params, ctx)
    return _serialize_submission(
        op, original, sub, ctx, read_only=read_only, guard=guard
    )


def _stream_fingerprint(
    stream: BinaryIO, path: Path, expected: queries.ArtifactIdentity
) -> str:
    size = expected.size
    digest = hashlib.sha256(b"wgse-fp1\0" + str(size).encode() + b"\0")
    if size <= FULL_FINGERPRINT_LIMIT:
        stream.seek(0)
        data = stream.read(size + 1)
        if len(data) != size:
            raise RequestError(
                409, "file_changed", "The saved file changed after this job finished."
            )
        digest.update(data)
    else:
        for offset in (
            0,
            (size - _FINGERPRINT_BLOCK) // 2,
            size - _FINGERPRINT_BLOCK,
        ):
            stream.seek(offset)
            block = stream.read(_FINGERPRINT_BLOCK)
            if len(block) != _FINGERPRINT_BLOCK:
                raise RequestError(
                    409,
                    "file_changed",
                    "The saved file changed after this job finished.",
                )
            digest.update(block)
    queries._verify_opened_identity(stream, path, expected)
    return FINGERPRINT_PREFIX + digest.hexdigest()


def _pinned_bands(
    candidate: Mapping[str, object],
    allowed: list[str],
    bins_identity: queries.ArtifactIdentity,
    region: str | None,
) -> dict[str, Any] | None:
    raw_path = candidate.get("canonical_path") or candidate.get("path")
    digest = candidate.get("fingerprint")
    if (
        not isinstance(raw_path, str)
        or not isinstance(digest, str)
        or not 0 < bins_identity.size <= coverage_results._MAX_BANDS_BYTES
    ):
        return None
    target_path = Path(os.path.normpath(os.path.expanduser(raw_path)))
    try:
        with queries.open_pinned_artifact(raw_path, allowed, bins_identity) as stream:
            content = stream.read(coverage_results._MAX_BANDS_BYTES + 1)
            if len(content) != bins_identity.size:
                return None
            queries._verify_opened_identity(stream, target_path, bins_identity)
    except RequestError:
        return None
    computed = hashlib.sha256(
        f"wgse-fp1\0{bins_identity.size}\0".encode() + content
    ).hexdigest()
    if digest != f"wgse-fp1:{computed}":
        return None
    parsed = coverage_results.parse_bands_bytes(content, region)
    return dict(parsed) if parsed is not None else None


def _handle_job_coverage(
    req: Mapping[str, Any], ctx: PreflightContext
) -> dict[str, Any]:
    raw_job = _object_field(req, "job")
    if not raw_job:
        raise RequestError(400, "usage", "'job' must be a JSON object.")
    op_name = raw_job.get("op")
    if op_name not in coverage_results.OPERATIONS:
        raise RequestError(
            404, "no_coverage_result", "This job did not calculate coverage."
        )
    if ctx.allowed is None:
        raise RequestError(
            403, "path_not_allowed", "The saved file is no longer accessible."
        )
    resolve = library_lineage.lineage_path_resolver(ctx.allowed)
    job = cast(JobView, raw_job)
    receipt = coverage_results.coverage_receipt(job, resolve)
    if receipt is None:
        raise RequestError(
            409,
            "coverage_source_unverified",
            "The alignment for this result could not be verified.",
        )
    source, summary = receipt
    expected = ctx.expected_identity
    if expected is None and req.get("expected_identity") is not None:
        expected = _parse_expected_identity(req.get("expected_identity"))
    if expected is None:
        raise RequestError(
            400,
            "usage",
            "Missing expected_identity pin for coverage source verification.",
        )
    bins_identity = _parse_expected_identity(req.get("bins_identity"))

    with without_dataless_materialization():
        source_path = Path(source.identity.path)
        try:
            with queries.open_pinned_artifact(
                source.identity.path, ctx.allowed, expected
            ) as stream:
                computed = _stream_fingerprint(stream, source_path, expected)
        except online_only_approval.OnlineOnlyRefused:
            raise
        except RequestError:
            raise RequestError(
                409,
                "coverage_source_unverified",
                "The alignment for this result could not be verified.",
            ) from None
        if computed != source.digest:
            raise RequestError(
                409,
                "coverage_source_unverified",
                "The alignment for this result could not be verified.",
            )

        outcome: CoverageOutcome = {"summary": summary}
        params = raw_job.get("params")
        params_map = params if isinstance(params, Mapping) else {}
        if (
            op_name == coverage_results.COVERAGE
            and params_map.get("quick") is not True
            and (params_map.get("bins") is True or params_map.get("with_bins") is True)
            and not params_map.get("by")
        ):
            result_obj = raw_job.get("result")
            outputs = (
                result_obj.get("outputs") if isinstance(result_obj, Mapping) else None
            )
            candidates = (
                [
                    row
                    for row in outputs
                    if isinstance(row, Mapping) and row.get("role") == "coverage_bins"
                ]
                if isinstance(outputs, list)
                else []
            )
            bands: dict[str, Any] | None = None
            if (
                len(candidates) == 1
                and candidates[0].get("kind") == "tsv"
                and (
                    not isinstance(candidates[0].get("artifact"), Mapping)
                    or cast(Mapping[str, Any], candidates[0]["artifact"]).get(
                        "retained"
                    )
                    is not False
                )
            ):
                if bins_identity is not None:
                    bands = _pinned_bands(
                        candidates[0], ctx.allowed, bins_identity, summary.get("region")
                    )
            if bands is not None:
                outcome["bands"] = cast(Any, bands)
            else:
                outcome["bands_unavailable"] = True
    return dict(outcome)


def _snapshot_from_request(req: Mapping[str, Any]) -> job_record.JobSnapshot:
    raw_job = _object_field(req, "job")
    job_id = raw_job.get("id")
    op_name = raw_job.get("op")
    status = raw_job.get("status")
    params = raw_job.get("params")
    if (
        not isinstance(job_id, str)
        or not job_id
        or not isinstance(op_name, str)
        or not op_name
        or not isinstance(status, str)
        or not isinstance(params, Mapping)
    ):
        raise RequestError(400, "usage", "'job' must contain id, op, status, params.")
    params_dict = dict(params)
    view_dict: dict[str, Any] = {
        "id": job_id,
        "op": op_name,
        "kind": raw_job.get("kind") or "job",
        "status": cast(Status, status),
        "created": str(raw_job.get("created") or ""),
        "params": params_dict,
    }
    if isinstance(raw_job.get("started"), str) and raw_job["started"]:
        view_dict["started"] = raw_job["started"]
    if raw_job.get("lane") == "download" or download_jobs.is_download(
        op_name, params_dict
    ):
        view_dict["lane"] = "download"
    return job_record.JobSnapshot(_data=cast(JobView, view_dict), card=None)


def _handle_prepare_analysis_batch(
    req: Mapping[str, Any], ctx: PreflightContext, guard: PathGuard | None
) -> dict[str, Any]:
    body = req.get("body")
    if not isinstance(body, Mapping) or set(body) not in ({"op", "jobs"}, {"jobs"}):
        raise _batch_usage()
    allow_online_only = bool(req.get("allow_online_only"))
    mixed = "op" not in body
    shared = body.get("op")
    requested = body["jobs"]
    if (
        (not mixed and shared not in _BATCH_OPERATIONS)
        or not isinstance(requested, list)
        or not 1 <= len(requested) <= _BATCH_MAX_JOBS
    ):
        raise _batch_usage()

    batch_guard = guard if guard is not None else _fail_closed_guard(ctx)
    fields = {"id", "op", "params"} if mixed else {"id", "params"}
    submissions: dict[str, tuple[Operation, Params, job_paths.Submission]] = {}

    for entry in requested:
        if not isinstance(entry, Mapping) or set(entry) != fields:
            raise _batch_usage()
        job_id = entry["id"]
        params = entry["params"]
        name = entry["op"] if mixed else shared
        if (
            not isinstance(job_id, str)
            or job_id in submissions
            or not isinstance(params, Mapping)
            or not isinstance(name, str)
            or (
                mixed
                and name not in CALLER_OPERATIONS
                and name not in _BATCH_OPERATIONS
            )
        ):
            raise _batch_usage()
        op = find(name)
        job_paths.require_uuid4(job_id)
        offline_in: dict[str, Any] = {
            **dict(params),
            "network": "off",
            "download": False,
        }
        if "allow_large_download" in offline_in:
            offline_in["allow_large_download"] = False
        offline = op.without_retired(offline_in)
        try:
            original = params_from_json(op, offline)
            if guard is None:
                _check_destructive_independent(original, ctx)
            sub = job_paths.prepare_submission(
                op,
                offline,
                batch_guard,
                allowed=ctx.allowed,
                network="off",
                allow_large_download=False,
                rerun=False,
                default_outdir=ctx.default_outdir,
                allow_online_only=allow_online_only,
                batch_job_id=job_id,
            )
            if guard is None:
                _check_destructive_independent(sub.params, ctx)
            sub.require_valid()
            if mixed and name in CALLER_OPERATIONS:
                diagnostics = preflight.inspect_submission(
                    name, sub, batch_guard, caller_checks=True
                ).diagnostics
                if issue := next(
                    (row for row in diagnostics if row["severity"] == "error"), None
                ):
                    raise RequestError(400, issue["code"], issue["message"])
        except RequestError as error:
            if not mixed:
                raise
            raise RequestError(error.status, error.code, f"{name}: {error}") from error
        submissions[job_id] = (op, original, sub)

    members = [sub for _, _, sub in submissions.values()]
    union_online = tuple(
        dict.fromkeys(p for member in members for p in member.online_only)
    )
    union_refs = tuple(
        dict.fromkeys(p for member in members for p in member.unconfirmed_references)
    )
    union_anns = tuple(
        dict.fromkeys(p for member in members for p in member.unconfirmed_annotations)
    )
    union_digest = (
        online_only_approval.online_only_digest(union_online, union_refs)
        if union_online or union_refs
        else ""
    )

    out_members: list[dict[str, Any]] = []
    for job_id, (op, original, sub) in submissions.items():
        item = _serialize_submission(op, original, sub, ctx)
        item["id"] = job_id
        out_members.append(item)

    return {
        "members": out_members,
        "online_only_files": [p.name for p in union_online],
        "online_only_keys": [
            online_only_approval.approval_path_key(p) for p in union_online
        ],
        "unconfirmed_references": online_only_approval.reference_names(union_refs),
        "unconfirmed_reference_keys": [
            online_only_approval.approval_path_key(p) for p in union_refs
        ],
        "unconfirmed_annotations": [p.name for p in union_anns],
        "online_only_digest": union_digest,
    }


def _handle_describe_rerun(
    req: Mapping[str, Any], ctx: PreflightContext, guard: PathGuard | None
) -> dict[str, Any]:
    snap = _snapshot_from_request(req)
    rerun_guard = guard if guard is not None else _fail_closed_guard(ctx)
    digest = _optional_str(req, "online_only_digest")
    plan = job_rerun_plan.describe_rerun(
        snap,
        rerun_guard,
        review=bool(req.get("review")),
        allow_online_only=bool(req.get("allow_online_only")),
        online_only_digest=digest,
    )
    return dict(plan)


def _handle_prepare_rerun(
    req: Mapping[str, Any], ctx: PreflightContext, guard: PathGuard | None
) -> dict[str, Any]:
    snap = _snapshot_from_request(req)
    rerun_guard = guard if guard is not None else _fail_closed_guard(ctx)
    job_rerun_plan.check_finished(snap)
    op = find(snap.op)
    values = op.without_retired(snap.params)

    resume = bool(req.get("resume"))
    offline = bool(req.get("offline"))
    download = bool(req.get("download"))
    plan = _optional_str(req, "plan")
    mode = _optional_str(req, "network")
    allow_large = bool(req.get("allow_large_download"))
    allow_online_only = bool(req.get("allow_online_only"))
    digest = _optional_str(req, "online_only_digest")

    if plan is not None or mode is not None:
        if not (resume == snap.is_download and download and not offline and plan) or (
            mode not in {"low", "full"}
        ):
            raise RequestError(
                400, "usage", "Expected an approved public download plan."
            )
        if not snap.is_download:
            with local_reads_only():
                job_paths.prepare_submission(
                    op,
                    {**values, "network": mode, "download": True},
                    rerun_guard,
                    allowed=ctx.allowed,
                    network=mode,
                    allow_large_download=allow_large,
                    rerun=True,
                    default_outdir=ctx.default_outdir,
                    allow_online_only=allow_online_only,
                ).require_admissible(
                    allow_online_only=allow_online_only,
                    online_only_digest=digest,
                )
        current = job_rerun_plan.describe_rerun(
            snap,
            rerun_guard,
            review=not snap.is_download,
            allow_online_only=allow_online_only,
            online_only_digest=digest,
        )
        if current["kind"] != "public-download" or current["plan"] != plan:
            raise RequestError(
                409, "download_plan_changed", "Review the download again."
            )
        values["network"] = mode

    if snap.is_download:
        if not (resume and download) or offline:
            raise RequestError(
                403,
                "download_confirmation_required",
                "Resume this transfer with resume=1&download=1, without offline=1.",
            )
        if snap.status not in {"cancelled", "interrupted", "failed"}:
            raise RequestError(409, "resume_unavailable", "This download finished.")
        if values.get("force"):
            raise RequestError(
                409,
                "resume_unavailable",
                "A forced download may not have replaced every selected file; "
                "start a new forced download to replace them all.",
            )
        values["allow_large_download"] = allow_large
    else:
        if (download or allow_large) and not plan:
            raise RequestError(
                400, "usage", "Expected an approved public download plan."
            )
        values["network"] = mode if plan else "off"
        values["allow_large_download"] = bool(plan and allow_large)
        if "download" in values or plan:
            values["download"] = bool(plan)
        if resume:
            if snap.status != "interrupted" or not job_record.supports_step_resume(
                values
            ):
                raise RequestError(
                    409,
                    "resume_unavailable",
                    "This job does not support step resume.",
                )
            values.update(restart=False, force_steps=[])
    if offline:
        values["network"] = "off"

    raw_job = _object_field(req, "job")
    was_isolated = bool(raw_job.get("isolated_outdir"))
    rerun_job_id = _optional_str(req, "job_id")
    rerun_isolated = was_isolated
    if not resume and not snap.is_download and was_isolated and rerun_job_id:
        saved_outdir = values.get("outdir")
        if isinstance(saved_outdir, str) and (
            isolated := job_paths.isolated_outdir_parent_and_prefix(
                op.name, saved_outdir
            )
        ):
            root, prefix = isolated
            job_paths.require_uuid4(rerun_job_id)
            values["outdir"] = str(root / f"{prefix}-{rerun_job_id}")
            rerun_isolated = True

    original = params_from_json(op, values)
    if guard is None:
        _check_destructive_independent(original, ctx)
    eff_net = values.get("network")
    sub = job_paths.prepare_submission(
        op,
        values,
        rerun_guard,
        allowed=ctx.allowed,
        network=eff_net if isinstance(eff_net, str) else "off",
        allow_large_download=bool(values.get("allow_large_download")),
        rerun=True,
        default_outdir=ctx.default_outdir,
        allow_online_only=allow_online_only,
        isolated_job_id=(
            rerun_job_id
            if not resume and not snap.is_download and not values.get("outdir")
            else None
        ),
    )
    if guard is None:
        _check_destructive_independent(sub.params, ctx)
    return _serialize_submission(
        op,
        original,
        sub,
        ctx,
        approved_download_plan=plan,
        isolated_outdir=bool(rerun_isolated or sub.isolated_outdir),
    )


def _handle_prepare_alternate_output(
    req: Mapping[str, Any], ctx: PreflightContext, guard: PathGuard | None
) -> dict[str, Any]:
    snap = _snapshot_from_request(req)
    alt_guard = guard if guard is not None else _fail_closed_guard(ctx)
    if (
        snap.status not in {"failed", "interrupted"}
        or snap.is_download
        or snap.op not in _REDIRECTABLE
    ):
        raise RequestError(
            409,
            "alternate_output_unavailable",
            "This job cannot change its output folder.",
        )
    outdir = req.get("outdir")
    if not isinstance(outdir, str) or not outdir:
        raise RequestError(400, "usage", "Expected an object with an output folder.")
    op = find(snap.op)
    saved = snap.params
    original_dir = saved.get("outdir")
    if not isinstance(original_dir, str) or not original_dir:
        raise RequestError(
            409, "original_output_unknown", "The original output folder is unknown."
        )
    destination = _check_alternate_destination(alt_guard, original_dir, outdir)
    values = op.without_retired(
        {key: value for key, value in saved.items() if key not in _RESET}
    )
    values.update(outdir=destination, network="off", allow_large_download=False)
    if issubclass(op.params, DownloadParams):
        values["download"] = False

    if bool(req.get("check")):
        offline_ctx = replace(ctx, network="off", allow_large_download=False)
        adapter = _EstimateAdapter(offline_ctx)
        est = preflight.estimate(
            {"op": snap.op, "params": values},
            alt_guard,
            adapter,
            rerun=True,
        )
        return {"check": True, "estimate": dict(est)}

    original = params_from_json(op, values)
    if guard is None:
        _check_destructive_independent(original, ctx)
    sub = job_paths.prepare_submission(
        op,
        values,
        alt_guard,
        allowed=ctx.allowed,
        network="off",
        allow_large_download=False,
        rerun=True,
        default_outdir=ctx.default_outdir,
        allow_online_only=bool(req.get("allow_online_only")),
    )
    if guard is None:
        _check_destructive_independent(sub.params, ctx)
    return {
        "check": False,
        "submission": _serialize_submission(op, original, sub, ctx),
    }


_PUBLIC_DOWNLOAD_SELECTORS = {
    "reference": ("ref/get", "genome"),
    "example": ("library/examples", "example_ids"),
    "example-tag": ("library/examples", "tag"),
    "example-all": ("library/examples", "all"),
}
_PUBLIC_DOWNLOAD_EXAMPLE_OPTIONS = {"method", "aspera_key", "force"}
_PUBLIC_DOWNLOAD_ANALYSIS_NETWORK_KEYS = {
    "network",
    "download",
    "allow_large_download",
}
_PUBLIC_DOWNLOAD_KEYS = {"kind", "id"}
_PUBLIC_DOWNLOAD_APPROVAL = {"plan", "network", "allow_large_download"}
_PUBLIC_DOWNLOAD_OP_PATTERN = re.compile(r"[a-z0-9-]+(?:/[a-z0-9-]+)*")
_PUBLIC_DOWNLOAD_ID_PATTERN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")
_PUBLIC_DOWNLOAD_PLAN_PATTERN = re.compile(r"[0-9a-f]{64}")


def _public_download_usage() -> RequestError:
    return RequestError(
        400, "usage", "Select a catalog reference, public resource or example."
    )


def _analysis_download_unavailable() -> RequestError:
    return RequestError(
        409,
        "analysis_download_unavailable",
        "Could not prepare a public download for these inputs. "
        "Check the selected options and try again.",
    )


def _public_download_selection(
    kind: str, identifier: str, options: object
) -> tuple[str, dict[str, Any]]:
    if not isinstance(options, Mapping):
        raise _public_download_usage()
    opts = dict(options)
    if kind == "analysis":
        cleaned = {
            key: value
            for key, value in opts.items()
            if key not in _PUBLIC_DOWNLOAD_ANALYSIS_NETWORK_KEYS
        }
        if identifier not in analysis_downloads.REVIEWABLE_ANALYSIS_OPS:
            raise RequestError(
                409,
                "analysis_download_unavailable",
                "This operation does not support reviewed public data downloads.",
            )
        return identifier, cleaned
    if kind == "resource":
        resource = reference_resources.RESOURCE_INSTALLS.get(identifier)
        if not resource:
            raise _public_download_usage()
        op_name, values, allowed_opts = resource
        if set(opts) - allowed_opts:
            raise _public_download_usage()
        return op_name, {**values, **opts}
    op_name, field = _PUBLIC_DOWNLOAD_SELECTORS[kind]
    if set(opts) - (_PUBLIC_DOWNLOAD_EXAMPLE_OPTIONS if kind != "reference" else set()):
        raise _public_download_usage()
    if "aspera_key" in opts and opts.get("method") != "aspera":
        raise _public_download_usage()
    extra = {"download": True} if kind != "reference" else {}
    if kind == "example-all":
        if identifier != "all":
            raise _public_download_usage()
        return op_name, {**opts, **extra, field: True}
    return op_name, {
        **opts,
        **extra,
        field: identifier if kind == "reference" else [identifier],
    }


def _set_public_download_library_ref(
    selection: dict[str, Any], kind: str, guard: PathGuard
) -> None:
    if kind == "resource" and "ref" in selection:
        ref_value = selection["ref"]
        if not isinstance(ref_value, str) or not ref_value:
            raise _public_download_usage()
        ref_path = Path(ref_value)
        guard.check_path("ref", ref_path)
        if ref_path.exists() and not ref_path.is_dir():
            raise _public_download_usage()
        return
    selection["ref"] = configured_reference_library(settings)


def _enforce_analysis_download_use_type(params: Params, guard: PathGuard) -> None:
    """Enforce central use_type policy on selected analysis resources/scores/trees."""
    from wgsextract_cli.api._params import with_config_defaults
    from wgsextract_cli.api._specs.health import HealthPgsParams
    from wgsextract_cli.api._specs.lineage import LineageMtParams
    from wgsextract_cli.core import haplogrep_trees, online_only, pgs
    from wgsextract_cli.policy import (
        require_allowed_haplogrep_tree,
        require_allowed_pgs_license_text,
        require_allowed_pgs_score,
    )

    filled = with_config_defaults(params)
    if isinstance(filled, LineageMtParams):
        for tid in haplogrep_trees.selected_tree_ids(filled.tree):
            require_allowed_haplogrep_tree(tid)
        return
    if isinstance(filled, HealthPgsParams):
        from wgsextract_cli.commands.health.pgs import selected_pgs_ids

        if filled.scoring_file:
            if (
                guard.refusal(filled.scoring_file) is None
                and filled.scoring_file.is_file()
                and online_only.may_read(filled.scoring_file)
            ):
                scoring = pgs.ScoringFile(filled.scoring_file, filled.build)
                if score_id := scoring.metadata.get("pgs_id"):
                    require_allowed_pgs_score(score_id)
                if license_header := scoring.metadata.get("license"):
                    require_allowed_pgs_license_text(
                        license_header,
                        score_id=scoring.metadata.get("pgs_id")
                        or filled.scoring_file.name,
                    )
            return
        ids = selected_pgs_ids(filled, strict=False)
        catalog_dir = (filled.outdir or filled.input.parent) / "pgs_catalog"
        for pgs_id in ids:
            require_allowed_pgs_score(pgs_id)
            metadata = catalog_dir / f"{pgs_id}.json"
            if (
                guard.refusal(metadata) is None
                and metadata.is_file()
                and online_only.may_read(metadata)
            ):
                try:
                    info = json.loads(metadata.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if isinstance(info, Mapping) and isinstance(info.get("license"), str):
                    require_allowed_pgs_license_text(
                        info["license"],
                        score_id=pgs_id,
                        license_url=f"{pgs.CATALOG_ORIGIN}/score/{pgs_id}/",
                    )


def _handle_prepare_public_download(
    req: Mapping[str, Any], ctx: PreflightContext, guard: PathGuard | None
) -> dict[str, Any]:
    body = req.get("body")
    if not isinstance(body, Mapping) or set(body) - {"options"} not in (
        _PUBLIC_DOWNLOAD_KEYS,
        _PUBLIC_DOWNLOAD_KEYS | _PUBLIC_DOWNLOAD_APPROVAL,
    ):
        raise _public_download_usage()
    kind, identifier = body["kind"], body["id"]
    if not isinstance(kind, str) or not isinstance(identifier, str):
        raise _public_download_usage()
    if kind == "analysis":
        if not _PUBLIC_DOWNLOAD_OP_PATTERN.fullmatch(identifier):
            raise _public_download_usage()
    elif (
        kind not in {*_PUBLIC_DOWNLOAD_SELECTORS, "resource"}
        or not _PUBLIC_DOWNLOAD_ID_PATTERN.fullmatch(identifier)
        or identifier.isdigit()
    ):
        raise _public_download_usage()

    op_name, selection = _public_download_selection(
        kind, identifier, body.get("options", {})
    )
    op = find(op_name)
    review = "plan" not in body
    mode = "off" if review else body["network"]
    if not review:
        if (
            not isinstance(mode, str)
            or mode not in ("low", "full")
            or not isinstance(body["plan"], str)
            or not _PUBLIC_DOWNLOAD_PLAN_PATTERN.fullmatch(body["plan"])
            or type(body["allow_large_download"]) is not bool
        ):
            raise _public_download_usage()
        listener_net = ctx.network if ctx.network in NETWORK_MODES else None
        effective = max(listener_net or mode, mode, key=NETWORK_MODES.index)
        if effective == "off" or (
            effective == "low" and not body["allow_large_download"]
        ):
            raise RequestError(
                403,
                "download_network_blocked",
                "Network policy blocks this download.",
            )

    dl_guard = guard if guard is not None else _fail_closed_guard(ctx)
    config_path = Path(ctx.config_path) if ctx.config_path else None
    workspace_dir = Path(ctx.workspace_dir) if ctx.workspace_dir else None
    with scoped_config(config_path, workspace_dir=workspace_dir):
        if kind == "resource":
            from wgsextract_cli.core.utils import UsageError
            from wgsextract_cli.policy import require_allowed_use_if_listed

            try:
                require_allowed_use_if_listed(identifier)
            except UsageError as error:
                raise RequestError(403, "use_type_disallowed", str(error)) from None
        if kind == "reference" or (
            kind == "resource"
            and (op_name.startswith("ref/") or op_name == "data/get")
            and identifier not in ("test-genome", "vep")
        ):
            _set_public_download_library_ref(selection, kind, dl_guard)
        allow_large = False if review else bool(body["allow_large_download"])
        extra: dict[str, Any] = {
            "network": mode,
            "allow_large_download": allow_large,
        }
        if kind == "analysis":
            extra["download"] = not review
        raw_values = {**selection, **extra}
        launch_job_id = _optional_str(req, "job_id")
        with local_reads_only():
            original = params_from_json(op, raw_values)
            if guard is None:
                _check_destructive_independent(original, ctx)
            sub = job_paths.prepare_submission(
                op,
                raw_values,
                dl_guard,
                allowed=ctx.allowed,
                network=mode,
                allow_large_download=allow_large,
                rerun=False,
                default_outdir=ctx.default_outdir,
                allow_online_only=False,
                isolated_job_id=(
                    launch_job_id if not review and kind == "analysis" else None
                ),
            )
            if guard is None:
                _check_destructive_independent(sub.params, ctx)
            # Consent for public downloads never approves online-only inputs.
            sub.require_approved(frozenset())
            if kind == "analysis":
                from wgsextract_cli.core.utils import UsageError

                try:
                    _enforce_analysis_download_use_type(sub.params, dl_guard)
                except UsageError as error:
                    raise RequestError(403, "use_type_disallowed", str(error)) from None
        if kind == "analysis" and not analysis_downloads.can_review(
            identifier, selection
        ):
            raise RequestError(
                409,
                "analysis_download_unavailable",
                "This operation does not support reviewed public data downloads.",
            )
        plan = job_rerun_plan.public_download_plan(
            sub.params,
            dl_guard,
            unavailable=_analysis_download_unavailable if kind == "analysis" else None,
        )
        if review:
            return {"review": True, "plan": dict(plan)}
        if plan["plan"] != body["plan"]:
            raise RequestError(
                409, "download_plan_changed", "Review the download again."
            )
        return {
            "review": False,
            "plan": dict(plan),
            "submission": _serialize_submission(
                op, original, sub, ctx, approved_download_plan=plan["plan"]
            ),
        }


def _handle_list_lookups() -> list[dict[str, Any]]:
    return [
        {
            "name": query.name,
            "route": query.route,
            "summary": query.summary,
            "input_schema": query.schema,
        }
        for query in QUERIES.values()
    ]


def _handle_lookup(
    req: Mapping[str, Any], ctx: PreflightContext, guard: PathGuard | None
) -> dict[str, Any]:
    name = str(req.get("name") or "")
    if name not in QUERIES:
        raise RequestError(404, "unknown_op", f"Unknown lookup {name!r}.")
    lookup_guard = guard if guard is not None else _fail_closed_guard(ctx)
    query = QUERIES[name]
    raw_query = req.get("query")
    if raw_query is not None:
        if not isinstance(raw_query, Mapping):
            raise RequestError(400, "usage", "'query' must be a JSON object.")
        query_map: dict[str, list[str]] = {}
        for key, vals in raw_query.items():
            if (
                not isinstance(key, str)
                or not isinstance(vals, list)
                or not all(isinstance(v, str) for v in vals)
            ):
                raise RequestError(
                    400, "usage", "'query' values must be lists of strings."
                )
            query_map[key] = vals
        args = query.from_query_string(query_map)
    else:
        args = _object_field(req, "args")
    parsed = query.inputs.parse(args)

    expected = ctx.expected_identity
    if expected is None and req.get("expected_identity") is not None:
        expected = _parse_expected_identity(req.get("expected_identity"))

    if expected is not None:
        if ctx.allowed is None:
            raise RequestError(
                403, "path_not_allowed", "The saved file is no longer accessible."
            )
        target_path = Path(os.path.normpath(os.path.expanduser(parsed.path)))
        with (
            without_dataless_materialization(),
            queries.open_pinned_artifact(parsed.path, ctx.allowed, expected) as stream,
        ):
            if name == "report_section":
                return queries.report_section_from_stream(
                    stream, target_path, cast(ReportInputs, parsed), expected
                )
            if name == "query_variants":
                return dict(
                    queries.query_variants_from_stream(
                        stream, target_path, cast(VariantInputs, parsed), expected
                    )
                )
            if name == "read_manifest":
                return queries.read_manifest_from_stream(
                    stream, target_path, cast(ManifestInputs, parsed), expected
                )
        raise RequestError(404, "unknown_op", f"Unknown lookup {name!r}.")

    target = queries._path(lookup_guard, parsed)
    if is_cloud_offline_path(target):
        raise online_only_approval.OnlineOnlyRefused([target], changed=False)
    with without_dataless_materialization():
        if name == "report_section":
            target = queries._report_file(lookup_guard, target)
            if is_cloud_offline_path(target):
                raise online_only_approval.OnlineOnlyRefused([target], changed=False)
        return dict(query.run(lookup_guard, args))


def _handle_capabilities() -> dict[str, Any]:
    return dict(preflight.capabilities())


def _handle_list_working_copies(ctx: PreflightContext) -> dict[str, Any]:
    guard = _fail_closed_guard(ctx)
    config = Path(ctx.config_path) if ctx.config_path else None
    workspace_dir = Path(ctx.workspace_dir) if ctx.workspace_dir else None
    overrides = cast("WorkingCopyOverrides", ctx.working_copy_overrides or {})
    return dict(
        working_copies.inventory(config, guard, overrides, workspace_dir=workspace_dir)
    )


def _handle_remove_working_copy(
    req: Mapping[str, Any], ctx: PreflightContext
) -> dict[str, Any]:
    key = req.get("id")
    if (
        not isinstance(key, str)
        or len(key) != 64
        or any(ch not in "0123456789abcdef" for ch in key)
    ):
        raise RequestError(400, "usage", "'id' must be a 64-character hex digest.")
    guard = _fail_closed_guard(ctx)
    config = Path(ctx.config_path) if ctx.config_path else None
    workspace_dir = Path(ctx.workspace_dir) if ctx.workspace_dir else None
    overrides = cast("WorkingCopyOverrides", ctx.working_copy_overrides or {})
    return dict(
        working_copies.remove(
            config, guard, key, overrides, workspace_dir=workspace_dir
        )
    )


def _error_response(
    status: int,
    code: str,
    message: str,
    *,
    online_only: OnlineOnlyErrorPayload | None = None,
) -> ErrorResponse:
    error: ErrorPayload = {
        "status": status,
        "code": code,
        "message": message,
    }
    if online_only is not None:
        error["online_only"] = online_only
    return {"ok": False, "error": error}


def handle_request(req: Mapping[str, Any]) -> HelperResponse:
    """Dispatch one decoded JSON preflight request and return the response envelope."""
    try:
        ctx = parse_context(req.get("context"))
        if ctx.config_path or ctx.workspace_dir:
            use_config(ctx.config_path, workspace_dir=ctx.workspace_dir)
        guard = _make_guard(ctx)
        action = req.get("action")
        if action == "list_ops":
            return {"ok": True, "data": _handle_list_ops()}
        if action == "openapi":
            return {"ok": True, "data": _handle_openapi()}
        if action == "describe_op":
            return {"ok": True, "data": _handle_describe_op(req, ctx)}
        if action == "estimate":
            return {"ok": True, "data": _handle_estimate(req, ctx, guard)}
        if action == "prepare":
            return {"ok": True, "data": _handle_prepare(req, ctx, guard)}
        if action == "list_lookups":
            return {"ok": True, "data": _handle_list_lookups()}
        if action in {"lookup", "run_lookup"}:
            return {"ok": True, "data": _handle_lookup(req, ctx, guard)}
        if action == "capabilities":
            return {"ok": True, "data": _handle_capabilities()}
        if action == "list_working_copies":
            return {"ok": True, "data": _handle_list_working_copies(ctx)}
        if action == "remove_working_copy":
            return {"ok": True, "data": _handle_remove_working_copy(req, ctx)}
        if action == "job_coverage":
            return {"ok": True, "data": _handle_job_coverage(req, ctx)}
        if action == "prepare_analysis_batch":
            return {"ok": True, "data": _handle_prepare_analysis_batch(req, ctx, guard)}
        if action == "describe_rerun":
            return {"ok": True, "data": _handle_describe_rerun(req, ctx, guard)}
        if action == "prepare_rerun":
            return {"ok": True, "data": _handle_prepare_rerun(req, ctx, guard)}
        if action == "prepare_alternate_output":
            return {
                "ok": True,
                "data": _handle_prepare_alternate_output(req, ctx, guard),
            }
        if action == "prepare_public_download":
            return {
                "ok": True,
                "data": _handle_prepare_public_download(req, ctx, guard),
            }
        if action == "library_scan":
            return {
                "ok": True,
                "data": library_scan_helper.handle_library_scan_quick(req),
            }
        if action == "library_scan_validate":
            return {
                "ok": True,
                "data": library_scan_helper.handle_library_scan_validate(req),
            }
        if action == "library_import":
            return {
                "ok": True,
                "data": library_scan_helper.handle_library_import(req),
            }
        raise RequestError(400, "usage", f"Unknown preflight action {action!r}.")
    except RequestError as err:
        online_only: OnlineOnlyErrorPayload | None = None
        if isinstance(err, online_only_approval.OnlineOnlyRefused):
            online_only = {
                "files": err.files,
                "references": err.references,
                "digest": err.digest,
            }
        return _error_response(err.status, err.code, str(err), online_only=online_only)
    except Exception as exc:
        return _error_response(500, "internal", f"Preflight failed: {exc}")


def _write_response(stdout: TextIO, payload: HelperResponse) -> None:
    stdout.write(json.dumps(payload, separators=(",", ":"), default=str) + "\n")
    stdout.flush()


def run_stream(
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    *,
    max_request_bytes: int = MAX_REQUEST_BYTES,
    allowed_actions: frozenset[str] | None = None,
) -> int:
    """Read one bounded JSON request from ``stdin`` and write one JSON line to ``stdout``."""
    in_stream = sys.stdin if stdin is None else stdin
    out_stream = sys.stdout if stdout is None else stdout

    raw = in_stream.read(max_request_bytes + 1)
    if len(raw) > max_request_bytes or len(raw.encode("utf-8")) > max_request_bytes:
        _write_response(
            out_stream,
            _error_response(
                413,
                "too_large",
                f"Preflight request exceeded {max_request_bytes} bytes.",
            ),
        )
        return 0

    try:
        decoded: object = json.loads(raw or "{}")
    except json.JSONDecodeError as exc:
        _write_response(
            out_stream,
            _error_response(400, "usage", f"Invalid preflight JSON request: {exc}"),
        )
        return 0

    if not isinstance(decoded, Mapping):
        _write_response(
            out_stream,
            _error_response(400, "usage", "Preflight request must be a JSON object."),
        )
        return 0

    if allowed_actions is not None and decoded.get("action") not in allowed_actions:
        _write_response(
            out_stream,
            _error_response(
                400,
                "usage",
                f"Action {decoded.get('action')!r} is not permitted in this mode.",
            ),
        )
        return 0

    _write_response(out_stream, handle_request(decoded))
    return 0


def run_scan_stream(
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    *,
    max_request_bytes: int = MAX_REQUEST_BYTES,
) -> int:
    """Read one JSON line from ``stdin`` and stream deep-scan progress until EOF/cancel."""
    in_stream = sys.stdin if stdin is None else stdin
    out_stream = sys.stdout if stdout is None else stdout

    raw = in_stream.readline(max_request_bytes + 1)
    if len(raw) > max_request_bytes or len(raw.encode("utf-8")) > max_request_bytes:
        out_stream.write(
            json.dumps(
                {
                    "event": "error",
                    "error": {
                        "status": 413,
                        "code": "too_large",
                        "message": f"Scan request exceeded {max_request_bytes} bytes.",
                    },
                },
                separators=(",", ":"),
            )
            + "\n"
        )
        out_stream.flush()
        return 0
    try:
        decoded: object = json.loads(raw or "{}")
    except json.JSONDecodeError as exc:
        out_stream.write(
            json.dumps(
                {
                    "event": "error",
                    "error": {
                        "status": 400,
                        "code": "usage",
                        "message": f"Invalid scan JSON request: {exc}",
                    },
                },
                separators=(",", ":"),
            )
            + "\n"
        )
        out_stream.flush()
        return 0
    if not isinstance(decoded, Mapping):
        out_stream.write(
            json.dumps(
                {
                    "event": "error",
                    "error": {
                        "status": 400,
                        "code": "usage",
                        "message": "Scan request must be a JSON object.",
                    },
                },
                separators=(",", ":"),
            )
            + "\n"
        )
        out_stream.flush()
        return 0

    ctx = parse_context(decoded.get("context"))
    if ctx.config_path or ctx.workspace_dir:
        use_config(ctx.config_path, workspace_dir=ctx.workspace_dir)
    library_scan_helper.run_library_scan_stream(decoded, in_stream, out_stream)
    return 0


MAX_LIBRARY_IMPORT_REQUEST_BYTES = 128 << 20


def run_serve_loop(
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    *,
    max_request_bytes: int = MAX_REQUEST_BYTES,
) -> int:
    """Serve newline-delimited JSON preflight requests until EOF on ``stdin``."""
    from wgsextract_cli.server import library_mygenomes

    in_stream = sys.stdin if stdin is None else stdin
    out_stream = sys.stdout if stdout is None else stdout

    # Protocol handshake so the Go daemon can verify --serve support before
    # dispatching requests and fall back to one-shot mode on older CLIs.
    out_stream.write(
        json.dumps({"ready": True, "protocol": 1}, separators=(",", ":")) + "\n"
    )
    out_stream.flush()

    while True:
        raw = in_stream.readline(max_request_bytes + 1)
        if not raw:
            return 0
        if len(raw) > max_request_bytes or len(raw.encode("utf-8")) > max_request_bytes:
            _write_response(
                out_stream,
                _error_response(
                    413,
                    "too_large",
                    f"Preflight request exceeded {max_request_bytes} bytes.",
                ),
            )
            return 0
        # Ignore a truncated partial write at EOF (no trailing newline) so an
        # interrupted client write can never execute a half-delivered request.
        if not raw.endswith("\n"):
            return 0
        try:
            decoded: object = json.loads(raw)
        except json.JSONDecodeError as exc:
            _write_response(
                out_stream,
                _error_response(400, "usage", f"Invalid preflight JSON request: {exc}"),
            )
            continue
        if not isinstance(decoded, Mapping):
            _write_response(
                out_stream,
                _error_response(
                    400, "usage", "Preflight request must be a JSON object."
                ),
            )
            continue
        ctx_raw = decoded.get("context")
        cfg_path = (
            str(ctx_raw["config_path"])
            if isinstance(ctx_raw, Mapping)
            and isinstance(ctx_raw.get("config_path"), str)
            and ctx_raw["config_path"].strip()
            else None
        )
        ws_dir = (
            str(ctx_raw["workspace_dir"])
            if isinstance(ctx_raw, Mapping)
            and isinstance(ctx_raw.get("workspace_dir"), str)
            and ctx_raw["workspace_dir"].strip()
            else None
        )
        # Keep stdout exclusively for NDJSON responses, reload config fresh, and
        # invalidate the process-global catalog allowlist cache per turn.
        library_mygenomes.clear_allowed_cache()
        with contextlib.redirect_stdout(sys.stderr):
            try:
                with scoped_config(cfg_path, workspace_dir=ws_dir):
                    response = handle_request(decoded)
            except Exception as exc:
                response = _error_response(500, "internal", f"Preflight failed: {exc}")
            finally:
                library_mygenomes.clear_allowed_cache()
        _write_response(out_stream, response)


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "--serve":
        return run_serve_loop()
    if len(sys.argv) > 1 and sys.argv[1] == "--stream-scan":
        return run_scan_stream()
    if len(sys.argv) > 1 and sys.argv[1] == "--library-import":
        return run_stream(
            max_request_bytes=MAX_LIBRARY_IMPORT_REQUEST_BYTES,
            allowed_actions=frozenset({"library_import"}),
        )
    return run_stream()


def _exit_process(code: int) -> None:
    """Exit the helper process, avoiding Linux pyarrow C++ static destructor hangs.

    On Linux, pyarrow 26.x's C++ ThreadPool static destructor can deadlock during
    interpreter teardown after the JSON response has already been flushed, holding
    stdout open until the Go daemon's preflight timeout. Flush stdio (and save
    active coverage data, if any) before ``os._exit`` when ``pyarrow`` was loaded.
    """
    if sys.platform.startswith("linux") and "pyarrow" in sys.modules:
        try:
            for stream in (sys.stdout, sys.stderr):
                try:
                    stream.flush()
                except Exception:
                    pass
            cov_mod = sys.modules.get("coverage")
            if cov_mod is not None:
                current = getattr(getattr(cov_mod, "Coverage", None), "current", None)
                if callable(current):
                    active = current()
                    if active is not None:
                        active.stop()
                        active.save()
        except Exception:
            pass
        finally:
            os._exit(code)
    raise SystemExit(code)


if __name__ == "__main__":
    _exit_process(main())

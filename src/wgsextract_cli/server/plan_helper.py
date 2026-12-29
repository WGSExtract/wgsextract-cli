"""Bounded JSON stdin/stdout domain-preflight helper for ``wgsextractd``.

Invoked as ``python -m wgsextract_cli.server.plan_helper`` by the Go daemon's
``PythonPreflightEvaluator`` to delegate bioinformatics operation cataloging,
resource estimation, submission preflight, and read-only lookups without
instantiating ``JobManager`` or touching ``owner.guard``.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO, TypedDict, cast


def _announce_serve(stdout: TextIO) -> None:
    stdout.write('{"ready":true,"protocol":1}\n')
    stdout.flush()


# The banner confirms protocol support, not that all imports have finished.
# Otherwise a slow import can exhaust the handshake deadline and make the
# daemon repeat the same cold start in a one-shot process.
_SERVE_ENTRYPOINT = __name__ == "__main__" and sys.argv[1:2] == ["--serve"]

# Bounds a single preflight request read from stdin (characters and UTF-8 bytes).
MAX_REQUEST_BYTES = 4 * 1024 * 1024

if _SERVE_ENTRYPOINT:
    _announce_serve(sys.stdout)
try:
    with contextlib.ExitStack() as _startup:
        if _SERVE_ENTRYPOINT:
            _startup.enter_context(contextlib.redirect_stdout(sys.stderr))

        from wgsextract_cli.api._params import Params
        from wgsextract_cli.api._runtime import use_config
        from wgsextract_cli.core import read_scope
        from wgsextract_cli.core.config import scoped_config
        from wgsextract_cli.core.config import settings as settings
        from wgsextract_cli.core.dataless_io import without_dataless_materialization
        from wgsextract_cli.core.folder_scope import is_network_path
        from wgsextract_cli.core.paths import is_cloud_offline_path
        from wgsextract_cli.core.working_copies import WorkingCopyOverrides

        from . import (
            job_paths,
            library_scan_helper,
            library_variant_facts,
            online_only_approval,
            plan_helper_coverage,
            plan_helper_downloads,
            plan_helper_rerun,
            preflight,
            queries,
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
        from .transport import JobOrigin
except Exception as exc:
    if not _SERVE_ENTRYPOINT:
        raise
    # The daemon has already accepted the banner. Give its pending request a
    # diagnostic instead of EOF, without retrying imports or emitting a traceback.
    if sys.stdin.readline(MAX_REQUEST_BYTES + 1):
        message = f"Could not load required Python modules: {type(exc).__name__}: {exc}"
        sys.stdout.write(
            json.dumps(
                {
                    "ok": False,
                    "error": {
                        "status": 503,
                        "code": "preflight_unavailable",
                        "message": message[:256],
                    },
                },
                separators=(",", ":"),
            )
            + "\n"
        )
        sys.stdout.flush()
    raise SystemExit(1) from None

# Canonical preflight bridge action names shared with daemon/internal/jobs/preflight_actions.go.
ACTION_LIST_OPS = "list_ops"
ACTION_OPENAPI = "openapi"
ACTION_DESCRIBE_OP = "describe_op"
ACTION_ESTIMATE = "estimate"
ACTION_PREPARE = "prepare"
ACTION_LIST_LOOKUPS = "list_lookups"
ACTION_LOOKUP = "lookup"
ACTION_CAPABILITIES = "capabilities"
ACTION_LIST_WORKING_COPIES = "list_working_copies"
ACTION_REMOVE_WORKING_COPY = "remove_working_copy"
ACTION_JOB_COVERAGE = "job_coverage"
ACTION_PREPARE_ANALYSIS_BATCH = "prepare_analysis_batch"
ACTION_DESCRIBE_RERUN = "describe_rerun"
ACTION_PREPARE_RERUN = "prepare_rerun"
ACTION_PREPARE_ALTERNATE_OUTPUT = "prepare_alternate_output"
ACTION_PREPARE_PUBLIC_DOWNLOAD = "prepare_public_download"
ACTION_LIBRARY_SCAN = "library_scan"
ACTION_LIBRARY_SCAN_VALIDATE = "library_scan_validate"
ACTION_LIBRARY_IMPORT = "library_import"

# Maps every canonical action to whether it is idempotent/safe to retry on a warm worker.
PREFLIGHT_ACTIONS: dict[str, bool] = {
    ACTION_LIST_OPS: True,
    ACTION_OPENAPI: True,
    ACTION_DESCRIBE_OP: True,
    ACTION_ESTIMATE: True,
    ACTION_PREPARE: True,
    ACTION_LIST_LOOKUPS: True,
    ACTION_LOOKUP: True,
    ACTION_CAPABILITIES: True,
    ACTION_LIST_WORKING_COPIES: True,
    ACTION_REMOVE_WORKING_COPY: False,
    ACTION_JOB_COVERAGE: True,
    ACTION_PREPARE_ANALYSIS_BATCH: True,
    ACTION_DESCRIBE_RERUN: True,
    ACTION_PREPARE_RERUN: True,
    ACTION_PREPARE_ALTERNATE_OUTPUT: True,
    ACTION_PREPARE_PUBLIC_DOWNLOAD: True,
    ACTION_LIBRARY_SCAN: True,
    ACTION_LIBRARY_SCAN_VALIDATE: True,
    ACTION_LIBRARY_IMPORT: False,
}

# Accepted legacy alias for ACTION_LOOKUP.
_ACTION_ALIASES: dict[str, str] = {"run_lookup": ACTION_LOOKUP}


class OnlineOnlyErrorPayload(TypedDict):
    files: list[str]
    references: list[str]
    digest: str


class ErrorPayload(TypedDict, total=False):
    status: int
    code: str
    message: str
    online_only: OnlineOnlyErrorPayload
    admitted_folder: dict[str, str]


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
    sorted_vcf_stamps: Mapping[str, object] | None = None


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
        sorted_vcf_stamps=_object_field(raw, "sorted_vcf_stamps") or None,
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
        sorted_vcf_stamps=ctx.sorted_vcf_stamps,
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
    payload: dict[str, Any] = {
        "op": op.name,
        "kind": op.kind,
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


def _handle_job_coverage(
    req: Mapping[str, Any], ctx: PreflightContext
) -> dict[str, Any]:
    return plan_helper_coverage.handle_job_coverage(
        req,
        ctx,
        object_field=_object_field,
        parse_expected_identity=_parse_expected_identity,
    )


def _handle_prepare_analysis_batch(
    req: Mapping[str, Any], ctx: PreflightContext, guard: PathGuard | None
) -> dict[str, Any]:
    return plan_helper_rerun.handle_prepare_analysis_batch(
        req,
        ctx,
        guard,
        fail_closed_guard=_fail_closed_guard,
        check_destructive=_check_destructive_independent,
        serialize_submission=_serialize_submission,
    )


def _handle_describe_rerun(
    req: Mapping[str, Any], ctx: PreflightContext, guard: PathGuard | None
) -> dict[str, Any]:
    return plan_helper_rerun.handle_describe_rerun(
        req,
        ctx,
        guard,
        object_field=_object_field,
        optional_str=_optional_str,
        fail_closed_guard=_fail_closed_guard,
    )


def _handle_prepare_rerun(
    req: Mapping[str, Any], ctx: PreflightContext, guard: PathGuard | None
) -> dict[str, Any]:
    return plan_helper_rerun.handle_prepare_rerun(
        req,
        ctx,
        guard,
        object_field=_object_field,
        optional_str=_optional_str,
        fail_closed_guard=_fail_closed_guard,
        check_destructive=_check_destructive_independent,
        serialize_submission=_serialize_submission,
    )


def _handle_prepare_alternate_output(
    req: Mapping[str, Any], ctx: PreflightContext, guard: PathGuard | None
) -> dict[str, Any]:
    return plan_helper_rerun.handle_prepare_alternate_output(
        req,
        ctx,
        guard,
        object_field=_object_field,
        fail_closed_guard=_fail_closed_guard,
        check_destructive=_check_destructive_independent,
        serialize_submission=_serialize_submission,
        make_estimate_adapter=_EstimateAdapter,
    )


def _handle_prepare_public_download(
    req: Mapping[str, Any], ctx: PreflightContext, guard: PathGuard | None
) -> dict[str, Any]:
    return plan_helper_downloads.handle_prepare_public_download(
        req,
        ctx,
        guard,
        optional_str=_optional_str,
        fail_closed_guard=_fail_closed_guard,
        check_destructive=_check_destructive_independent,
        serialize_submission=_serialize_submission,
    )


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


_ActionHandler = Callable[[Mapping[str, Any], PreflightContext, PathGuard | None], Any]

_ACTION_HANDLERS: dict[str, _ActionHandler] = {
    ACTION_LIST_OPS: lambda _req, _ctx, _guard: _handle_list_ops(),
    ACTION_OPENAPI: lambda _req, _ctx, _guard: _handle_openapi(),
    ACTION_DESCRIBE_OP: lambda req, ctx, _guard: _handle_describe_op(req, ctx),
    ACTION_ESTIMATE: lambda req, ctx, guard: _handle_estimate(req, ctx, guard),
    ACTION_PREPARE: lambda req, ctx, guard: _handle_prepare(req, ctx, guard),
    ACTION_LIST_LOOKUPS: lambda _req, _ctx, _guard: _handle_list_lookups(),
    ACTION_LOOKUP: lambda req, ctx, guard: _handle_lookup(req, ctx, guard),
    ACTION_CAPABILITIES: lambda _req, _ctx, _guard: _handle_capabilities(),
    ACTION_LIST_WORKING_COPIES: lambda _req, ctx, _guard: _handle_list_working_copies(
        ctx
    ),
    ACTION_REMOVE_WORKING_COPY: lambda req, ctx, _guard: _handle_remove_working_copy(
        req, ctx
    ),
    ACTION_JOB_COVERAGE: lambda req, ctx, _guard: _handle_job_coverage(req, ctx),
    ACTION_PREPARE_ANALYSIS_BATCH: lambda req, ctx, guard: (
        _handle_prepare_analysis_batch(req, ctx, guard)
    ),
    ACTION_DESCRIBE_RERUN: lambda req, ctx, guard: _handle_describe_rerun(
        req, ctx, guard
    ),
    ACTION_PREPARE_RERUN: lambda req, ctx, guard: _handle_prepare_rerun(
        req, ctx, guard
    ),
    ACTION_PREPARE_ALTERNATE_OUTPUT: lambda req, ctx, guard: (
        _handle_prepare_alternate_output(req, ctx, guard)
    ),
    ACTION_PREPARE_PUBLIC_DOWNLOAD: lambda req, ctx, guard: (
        _handle_prepare_public_download(req, ctx, guard)
    ),
    ACTION_LIBRARY_SCAN: lambda req, _ctx, _guard: (
        library_scan_helper.handle_library_scan_quick(req)
    ),
    ACTION_LIBRARY_SCAN_VALIDATE: lambda req, _ctx, _guard: (
        library_scan_helper.handle_library_scan_validate(req)
    ),
    ACTION_LIBRARY_IMPORT: lambda req, _ctx, _guard: (
        library_scan_helper.handle_library_import(req)
    ),
}


_MAX_LOOKUP_REDACTION_CHARS = 4 << 10
_MAX_LOOKUP_SUMMARY_BYTES = (
    1024  # Leaves room for the prefix in the daemon's 4 KiB line buffer.
)


def _lookup_failure_summary(req: Mapping[str, Any], exc: Exception) -> str:
    kind = type(exc).__name__
    try:
        message = exc.strerror if isinstance(exc, OSError) else str(exc)
        if message is None:
            return kind
        omitted = f"{kind}: lookup message omitted ({len(message)} characters)"
        if len(message) > _MAX_LOOKUP_REDACTION_CHARS:
            return omitted

        args = req.get("args")
        query = req.get("query")
        raw_paths = query.get("path") if isinstance(query, Mapping) else None
        if not isinstance(raw_paths, list):
            raw_paths = [args.get("path")] if isinstance(args, Mapping) else []
        paths = [path for path in raw_paths if isinstance(path, str)]
        if sum(map(len, paths)) > _MAX_LOOKUP_REDACTION_CHARS:
            return omitted

        from wgsextract_cli.core.issue_report import path_components
        from wgsextract_cli.core.issue_report.redaction import Redactor, file_stems

        stems = {stem for path in paths for stem in file_stems(path)}
        redactor = Redactor.for_this_computer(sensitive=stems | path_components(paths))
        summary = " ".join(redactor.text(f"{kind}: {message}").splitlines())
        # Do not cut through a value that the daemon's scrubber has yet to examine.
        return (
            summary
            if len(summary.encode("utf-8")) <= _MAX_LOOKUP_SUMMARY_BYTES
            else omitted
        )
    except Exception:
        return kind


def _request_action(req: Mapping[str, Any]) -> str | None:
    raw_action = req.get("action")
    return (
        _ACTION_ALIASES.get(raw_action, raw_action)
        if isinstance(raw_action, str)
        else None
    )


def _lookup_failure(
    req: Mapping[str, Any], exc: Exception, *, handler_started: bool
) -> ErrorResponse:
    # Before dispatch, exception text can name a config file outside the lookup path.
    # Keep the error response generic even if stderr fails.
    with contextlib.suppress(Exception):
        summary = (
            _lookup_failure_summary(req, exc)
            if handler_started
            else f"{type(exc).__name__}: lookup configuration failed"
        )
        print(f"preflight lookup: {summary}", file=sys.stderr)
    return _error_response(500, "internal", "Lookup failed.")


def handle_request(req: Mapping[str, Any]) -> HelperResponse:
    """Dispatch one decoded JSON preflight request and return the response envelope."""
    action = None
    handler_started = False
    try:
        action = _request_action(req)
        ctx = parse_context(req.get("context"))
        if ctx.config_path or ctx.workspace_dir:
            use_config(ctx.config_path, workspace_dir=ctx.workspace_dir)
        guard = _make_guard(ctx)
        handler = _ACTION_HANDLERS.get(action) if action is not None else None
        if handler is None:
            raise RequestError(
                400, "usage", f"Unknown preflight action {req.get('action')!r}."
            )
        handler_started = True
        return {"ok": True, "data": handler(req, ctx, guard)}
    except RequestError as err:
        online_only: OnlineOnlyErrorPayload | None = None
        if isinstance(err, online_only_approval.OnlineOnlyRefused):
            online_only = {
                "files": err.files,
                "references": err.references,
                "digest": err.digest,
            }
        response = _error_response(
            err.status, err.code, str(err), online_only=online_only
        )
        if isinstance(err, library_scan_helper.AdmittedFolderError):
            response["error"]["admitted_folder"] = err.admitted_folder
        return response
    except Exception as exc:
        if action == ACTION_LOOKUP:
            return _lookup_failure(req, exc, handler_started=handler_started)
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

    if allowed_actions is not None and (
        not isinstance(decoded.get("action"), str)
        or decoded.get("action") not in allowed_actions
    ):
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

    try:
        ctx = parse_context(decoded.get("context"))
    except RequestError as exc:
        out_stream.write(
            json.dumps(
                {
                    "event": "error",
                    "error": {
                        "status": exc.status,
                        "code": exc.code,
                        "message": str(exc),
                    },
                }
            )
            + "\n"
        )
        out_stream.flush()
        return 0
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

    if not _SERVE_ENTRYPOINT:
        _announce_serve(out_stream)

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
                if _request_action(decoded) == ACTION_LOOKUP:
                    response = _lookup_failure(decoded, exc, handler_started=False)
                else:
                    response = _error_response(
                        500, "internal", f"Preflight failed: {exc}"
                    )
            finally:
                library_mygenomes.clear_allowed_cache()
        _write_response(out_stream, response)


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "--serve":
        code = run_serve_loop()
        _ignore_sigterm_after_stdin_eof()
        return code
    if len(sys.argv) > 1 and sys.argv[1] == "--stream-scan":
        return run_scan_stream()
    if len(sys.argv) > 1 and sys.argv[1] == "--library-import":
        return run_stream(
            max_request_bytes=MAX_LIBRARY_IMPORT_REQUEST_BYTES,
            allowed_actions=frozenset({"library_import"}),
        )
    return run_stream()


def _ignore_sigterm_after_stdin_eof() -> None:
    """Let a ``--serve`` helper finish its normal exit after stdin EOF.

    The daemon closes stdin and signals SIGTERM at once; a SIGTERM landing during
    interpreter teardown interrupted atexit work such as coverage saves (#2846).
    The daemon's SIGKILL after its grace period still bounds a hung helper.
    """
    if sys.platform != "win32":
        # A thread-local mask leaves native/background threads exposed to SIGTERM.
        signal.signal(signal.SIGTERM, signal.SIG_IGN)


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

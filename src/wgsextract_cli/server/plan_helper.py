"""Bounded JSON stdin/stdout domain-preflight helper for ``wgsextractd``.

Invoked as ``python -m wgsextract_cli.server.plan_helper`` by the Go daemon's
``PythonPreflightEvaluator`` to delegate bioinformatics operation cataloging,
resource estimation, submission preflight, and read-only lookups without
instantiating ``JobManager`` or touching ``owner.guard``.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO, TypedDict, cast

from wgsextract_cli.api._params import Params
from wgsextract_cli.api._runtime import use_config
from wgsextract_cli.core.dataless_io import without_dataless_materialization
from wgsextract_cli.core.folder_scope import is_network_path
from wgsextract_cli.core.paths import is_cloud_offline_path
from wgsextract_cli.core.working_copies import WorkingCopyOverrides

from . import (
    job_paths,
    online_only_approval,
    preflight,
    queries,
    working_copies,
)
from .lookup_inputs import ManifestInputs, ReportInputs, VariantInputs
from .operations import (
    REFERENCE_REMOVAL,
    Operation,
    PathGuard,
    RequestError,
    find,
    operations,
    params_from_json,
)
from .queries import QUERIES

if TYPE_CHECKING:
    from .jobs import JobManager

# Bounds a single preflight request read from stdin (characters and UTF-8 bytes).
MAX_REQUEST_BYTES = 4 * 1024 * 1024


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
    default_outdir: str | None = None
    catalog_root: Path | None = None
    jobs_dir: str | None = None
    network: str | None = None
    allow_large_download: bool = False
    working_copy_overrides: dict[str, Any] | None = None
    local: bool = False
    expected_identity: queries.ArtifactIdentity | None = None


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
    ) -> job_paths.Submission:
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
        default_outdir=_optional_str(raw, "default_outdir"),
        catalog_root=Path(catalog_root_raw) if catalog_root_raw else None,
        jobs_dir=_optional_str(raw, "jobs_dir"),
        network=_optional_str(raw, "network"),
        allow_large_download=bool(raw.get("allow_large_download")),
        working_copy_overrides=overrides,
        local=bool(raw.get("local")),
        expected_identity=expected_identity,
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
    result = preflight.estimate(
        payload,
        est_guard,
        cast("JobManager", adapter),
        rerun=bool(req.get("rerun")),
        check_dependencies=bool(req.get("check_dependencies")),
        caller_checks=bool(req.get("caller_checks")),
    )
    return dict(result)


def _handle_prepare(
    req: Mapping[str, Any], ctx: PreflightContext, guard: PathGuard | None
) -> dict[str, Any]:
    op = find(str(req.get("op") or ""))
    raw_params = _object_field(req, "params")
    if req.get("read_only"):
        typed = params_from_json(op, raw_params, read_only=True)
        typed = replace(typed, **op.read_only_values())
        raw_params = op.request_values(typed)
    original = params_from_json(op, raw_params)
    if guard is None:
        _check_destructive_independent(original, ctx)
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
    )
    if guard is None:
        _check_destructive_independent(sub.params, ctx)
    write_folders = sorted(job_paths.write_folders(op, sub.values, ctx.default_outdir))
    return {
        "op": op.name,
        "kind": op.kind,
        "params": sub.values,
        "outdir": sub.outdir,
        "write_folders": write_folders,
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
    overrides = cast("WorkingCopyOverrides", ctx.working_copy_overrides or {})
    return dict(working_copies.inventory(config, guard, overrides))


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
    overrides = cast("WorkingCopyOverrides", ctx.working_copy_overrides or {})
    return dict(working_copies.remove(config, guard, key, overrides))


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
        if ctx.config_path:
            use_config(ctx.config_path)
        guard = _make_guard(ctx)
        action = req.get("action")
        if action == "list_ops":
            return {"ok": True, "data": _handle_list_ops()}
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

    _write_response(out_stream, handle_request(decoded))
    return 0


def main() -> int:
    return run_stream()


if __name__ == "__main__":
    raise SystemExit(main())

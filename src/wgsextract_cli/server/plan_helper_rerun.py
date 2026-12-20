"""Analysis batch, rerun, and alternate-output preflight handlers for ``plan_helper``."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast

from wgsextract_cli.api._network import DownloadParams
from wgsextract_cli.api._params import Params
from wgsextract_cli.core.online_only import local_reads_only

from . import (
    download_jobs,
    job_paths,
    job_record,
    job_rerun_plan,
    online_only_approval,
    preflight,
)
from .operation_specs import find_spec as find
from .path_guard import Operation, PathGuard, RequestError, params_from_json
from .preflight_callers import CALLER_OPERATIONS
from .transport import Job as JobView
from .transport import Status

if TYPE_CHECKING:
    from .plan_helper import PreflightContext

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


class _SerializeSubmission(Protocol):
    def __call__(
        self,
        op: Operation,
        original: Params,
        sub: job_paths.Submission,
        ctx: PreflightContext,
        *,
        read_only: bool = False,
        guard: PathGuard | None = None,
        approved_download_plan: str | None = None,
        isolated_outdir: bool | None = None,
    ) -> dict[str, Any]: ...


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


def _snapshot_from_request(
    req: Mapping[str, Any],
    object_field: Callable[[Mapping[str, Any], str], dict[str, Any]],
) -> job_record.JobSnapshot:
    raw_job = object_field(req, "job")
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


def handle_prepare_analysis_batch(
    req: Mapping[str, Any],
    ctx: PreflightContext,
    guard: PathGuard | None,
    *,
    fail_closed_guard: Callable[[PreflightContext], PathGuard],
    check_destructive: Callable[[Params, PreflightContext], None],
    serialize_submission: _SerializeSubmission,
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

    batch_guard = guard if guard is not None else fail_closed_guard(ctx)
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
                check_destructive(original, ctx)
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
                check_destructive(sub.params, ctx)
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
        item = serialize_submission(op, original, sub, ctx)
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


def handle_describe_rerun(
    req: Mapping[str, Any],
    ctx: PreflightContext,
    guard: PathGuard | None,
    *,
    object_field: Callable[[Mapping[str, Any], str], dict[str, Any]],
    optional_str: Callable[[Mapping[str, Any], str], str | None],
    fail_closed_guard: Callable[[PreflightContext], PathGuard],
) -> dict[str, Any]:
    snap = _snapshot_from_request(req, object_field)
    rerun_guard = guard if guard is not None else fail_closed_guard(ctx)
    digest = optional_str(req, "online_only_digest")
    plan = job_rerun_plan.describe_rerun(
        snap,
        rerun_guard,
        review=bool(req.get("review")),
        allow_online_only=bool(req.get("allow_online_only")),
        online_only_digest=digest,
    )
    return dict(plan)


def handle_prepare_rerun(
    req: Mapping[str, Any],
    ctx: PreflightContext,
    guard: PathGuard | None,
    *,
    object_field: Callable[[Mapping[str, Any], str], dict[str, Any]],
    optional_str: Callable[[Mapping[str, Any], str], str | None],
    fail_closed_guard: Callable[[PreflightContext], PathGuard],
    check_destructive: Callable[[Params, PreflightContext], None],
    serialize_submission: _SerializeSubmission,
) -> dict[str, Any]:
    snap = _snapshot_from_request(req, object_field)
    rerun_guard = guard if guard is not None else fail_closed_guard(ctx)
    job_rerun_plan.check_finished(snap)
    op = find(snap.op)
    values = op.without_retired(snap.params)

    resume = bool(req.get("resume"))
    offline = bool(req.get("offline"))
    download = bool(req.get("download"))
    plan = optional_str(req, "plan")
    mode = optional_str(req, "network")
    allow_large = bool(req.get("allow_large_download"))
    allow_online_only = bool(req.get("allow_online_only"))
    digest = optional_str(req, "online_only_digest")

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

    raw_job = object_field(req, "job")
    was_isolated = bool(raw_job.get("isolated_outdir"))
    rerun_job_id = optional_str(req, "job_id")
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
        check_destructive(original, ctx)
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
        check_destructive(sub.params, ctx)
    return serialize_submission(
        op,
        original,
        sub,
        ctx,
        approved_download_plan=plan,
        isolated_outdir=bool(rerun_isolated or sub.isolated_outdir),
    )


def handle_prepare_alternate_output(
    req: Mapping[str, Any],
    ctx: PreflightContext,
    guard: PathGuard | None,
    *,
    object_field: Callable[[Mapping[str, Any], str], dict[str, Any]],
    fail_closed_guard: Callable[[PreflightContext], PathGuard],
    check_destructive: Callable[[Params, PreflightContext], None],
    serialize_submission: _SerializeSubmission,
    make_estimate_adapter: Callable[[PreflightContext], Any],
) -> dict[str, Any]:
    snap = _snapshot_from_request(req, object_field)
    alt_guard = guard if guard is not None else fail_closed_guard(ctx)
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
        adapter = make_estimate_adapter(offline_ctx)
        est = preflight.estimate(
            {"op": snap.op, "params": values},
            alt_guard,
            adapter,
            rerun=True,
        )
        return {"check": True, "estimate": dict(est)}

    original = params_from_json(op, values)
    if guard is None:
        check_destructive(original, ctx)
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
        check_destructive(sub.params, ctx)
    return {
        "check": False,
        "submission": serialize_submission(op, original, sub, ctx),
    }

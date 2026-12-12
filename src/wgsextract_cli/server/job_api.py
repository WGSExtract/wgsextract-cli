"""Job listing and rerun options for the HTTP transport."""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from wgsextract_cli.core.online_only import local_reads_only
from wgsextract_cli.core.result_files import FileRecord

from . import online_only_approval
from .guided_results import GUIDED_OPERATIONS, available
from .http_request import read_json_body
from .job_history import MAX_HISTORY_REMOVE_IDS, MAX_JOB_ID_LENGTH
from .job_record import JobSnapshot, supports_step_resume
from .job_rerun_plan import check_finished, describe_rerun
from .jobs import JobManager
from .library_lineage import lineage_path_resolver
from .operations import PathGuard, RequestError, find
from .transport import DetailedJobs, JobHistoryRemoved, Jobs, JobSummary

if TYPE_CHECKING:
    from .http_api import Handler


def flag(query: dict[str, list[str]], name: str) -> bool:
    return query.get(name, ["0"])[-1].lower() in ("1", "true", "yes")


def wait_seconds(query: dict[str, list[str]]) -> float:
    try:
        seconds = float(query.get("wait", ["0"])[-1])
        if not math.isfinite(seconds):
            raise ValueError
    except ValueError:
        raise RequestError(400, "usage", "wait must be a number of seconds.") from None
    return min(max(seconds, 0.0), MAX_WAIT_SECONDS)


def list_jobs(
    manager: JobManager,
    query: dict[str, list[str]],
    *,
    guard: PathGuard | None,
    authenticated: bool,
    include_inputs: bool = False,
    desktop_session: bool = False,
) -> DetailedJobs | Jobs:
    if "source" in query:
        if guard is None:
            raise RequestError(
                403, "bad_host", "Source results require a local server."
            )
        if not authenticated:
            raise RequestError(
                401, "unauthorized", "Source results require a server token."
            )
        return source_results(manager, guard, query, desktop_session=desktop_session)
    filters = {
        key: nonblank
        for key, values in query.items()
        if (nonblank := [value for value in values if value])
    }
    status = filters.get("status", [None])[-1]
    if flag(filters, "detail"):
        jobs = manager.details(status)
        if not (include_inputs and guard is not None and authenticated):
            for job in jobs:
                job.pop("inputs", None)
                job.pop("analysis_key", None)
                if origin := job.get("origin"):
                    origin.pop("people", None)
        return DetailedJobs(jobs=jobs)
    return Jobs(jobs=manager.summaries(status))


def source_results(
    manager: JobManager,
    guard: PathGuard,
    query: dict[str, list[str]],
    *,
    desktop_session: bool,
) -> Jobs:
    sources = query["source"]
    if len(sources) != 1 or not sources[0] or set(query) != {"source"}:
        raise RequestError(400, "usage", "Expected one absolute source path.")
    resolve = lineage_path_resolver(guard.effective_allowed())
    if (path := resolve(sources[0], None)) is None:
        raise RequestError(
            403, "path_not_allowed", "Source is outside allowed folders."
        )
    candidates = manager.history.guided_candidates(path)
    source = FileRecord.describe(path, "input") if candidates else None
    found: list[JobSummary] = []
    seen: set[str] = set()
    if source and source.fingerprint:
        for job_id in candidates:
            snapshot = manager.get(job_id)
            if snapshot is None or snapshot.status != "succeeded":
                continue
            try:
                output_guard = manager.saved_output_guard(
                    guard, snapshot, desktop_session=desktop_session
                )
            except RequestError:
                continue
            job_resolve = (
                resolve
                if output_guard is guard
                else lineage_path_resolver(output_guard.effective_allowed())
            )
            job = snapshot.view()
            op = job["op"]
            if op in seen or not available(
                job,
                source,
                job_resolve,
                manager.history.matches_guided_alignment,
                params=snapshot.params,
            ):
                continue
            seen.add(op)
            found.append(
                {
                    "id": job_id,
                    "op": op,
                    "status": "succeeded",
                    "created": job["created"],
                    "finished": job.get("finished", job["created"]),
                }
            )
            if seen == GUIDED_OPERATIONS:
                break
    return Jobs(jobs=found)


def rerun(
    manager: JobManager,
    guard: PathGuard,
    job: JobSnapshot,
    query: dict[str, list[str]],
    *,
    desktop_session: bool = False,
) -> JobSnapshot:
    check_finished(job)
    op = find(job.op)
    values = op.without_retired(job.params)
    resume = flag(query, "resume")
    offline = flag(query, "offline")
    download = flag(query, "download")
    plan = query.get("plan", [None])[-1]
    mode = query.get("network", [None])[-1]
    if plan is not None or mode is not None:
        if not (resume == job.is_download and download and not offline and plan) or (
            mode not in {"low", "full"}
        ):
            raise RequestError(
                400, "usage", "Expected an approved public download plan."
            )
        if not job.is_download:
            # The plan may read an input's header: refuse an online-only input
            # the caller has not approved before describing it.
            with local_reads_only():
                manager.prepare_submission(
                    op,
                    {**values, "network": mode, "download": True},
                    guard,
                    rerun=True,
                    saved_fallback=job.output_fallback if desktop_session else None,
                    keep_destination=True,
                    desktop_session=desktop_session,
                    allow_online_only=flag(query, "allow_online_only"),
                ).require_admissible(
                    allow_online_only=flag(query, "allow_online_only"),
                    online_only_digest=online_only_digest(query),
                )
        current = describe_rerun(
            job,
            manager.saved_output_guard(guard, job, desktop_session=desktop_session),
            review=not job.is_download,
            allow_online_only=flag(query, "allow_online_only"),
            online_only_digest=online_only_digest(query),
        )
        if current["kind"] != "public-download" or current["plan"] != plan:
            raise RequestError(
                409, "download_plan_changed", "Review the download again."
            )
        # Use the caller's current policy, never a saved mode or bulk approval.
        values["network"] = mode
    if job.is_download:
        if not (resume and download) or offline:
            raise RequestError(
                403,
                "download_confirmation_required",
                "Resume this transfer with resume=1&download=1, without offline=1.",
            )
        if job.status not in {"cancelled", "interrupted", "failed"}:
            raise RequestError(409, "resume_unavailable", "This download finished.")
        if values.get("force"):
            raise RequestError(
                409,
                "resume_unavailable",
                "A forced download may not have replaced every selected file; "
                "start a new forced download to replace them all.",
            )
        values["allow_large_download"] = flag(query, "allow_large_download")
    else:
        if (download or flag(query, "allow_large_download")) and not plan:
            raise RequestError(
                400, "usage", "Expected an approved public download plan."
            )
        values["network"] = mode if plan else "off"
        values["allow_large_download"] = bool(
            plan and flag(query, "allow_large_download")
        )
        if "download" in values or plan:
            values["download"] = bool(plan)
        if resume:
            if job.status != "interrupted" or not supports_step_resume(values):
                raise RequestError(
                    409, "resume_unavailable", "This job does not support step resume."
                )
            values.update(restart=False, force_steps=[])
    if offline:
        values["network"] = "off"
    return manager.submit(
        op,
        values,
        guard=guard,
        card=job.card,
        rerun_of=job.id,
        origin=job.origin,
        saved_fallback=job.output_fallback if desktop_session else None,
        keep_destination=resume or plan is not None,
        desktop_session=desktop_session,
        approved_download_plan=plan,
        allow_online_only=flag(query, "allow_online_only"),
        online_only_digest=online_only_digest(query),
    )


def boolean_query(name: str, description: str) -> dict[str, Any]:
    return {
        "name": name,
        "in": "query",
        "schema": {"type": "boolean"},
        "description": description,
    }


REVIEW_DOWNLOAD = boolean_query(
    "download", "Review public data for a failed or interrupted analysis."
)
ALLOW_ONLINE_ONLY = boolean_query(
    "allow_online_only",
    "Confirm downloading online-only cloud input files.",
)
ONLINE_ONLY_DIGEST = {
    "name": online_only_approval.QUERY,
    "in": "query",
    "schema": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
    "description": "With allow_online_only, the digest from the 409 "
    "file_online_only or reference_unconfirmed response or the estimate: the "
    "job runs only if its online-only files (online_only.files) and the "
    "folders or manifests that left its reference unconfirmed "
    "(online_only.references) are still exactly the ones that response named.",
}


def online_only_digest(query: dict[str, list[str]]) -> str | None:
    return query.get(online_only_approval.QUERY, [None])[-1]


def alternate_output_path(
    job_id: dict[str, Any],
    preflight_response: dict[str, Any],
    job_response: dict[str, Any],
    errors: dict[str, Any],
) -> dict[str, Any]:
    return {
        "parameters": [job_id],
        "post": {
            "operationId": "alternate_output",
            "summary": "Check or submit an offline attempt with a different output folder",
            "description": "Supply X-WGSE-Job-ID when starting a new attempt.",
            "parameters": [
                boolean_query(
                    "check", "Check the folder and inputs without starting a job."
                ),
                ALLOW_ONLINE_ONLY,
                ONLINE_ONLY_DIGEST,
                {
                    "name": "X-WGSE-Job-ID",
                    "in": "header",
                    "schema": {"type": "string", "format": "uuid"},
                },
            ],
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "properties": {"outdir": {"type": "string"}},
                            "required": ["outdir"],
                            "additionalProperties": False,
                        }
                    }
                },
            },
            "responses": {"200": preflight_response, "202": job_response, **errors},
        },
    }


DETAIL = boolean_query(
    "detail", "Include progress, error and output and warning counts."
)
SOURCE = {
    "name": "source",
    "in": "query",
    "schema": {"type": "string"},
    "description": "Absolute allowed source path. Return the latest compatible saved result per guided operation, without status or detail filters.",
}
MAX_WAIT_SECONDS = 600.0
WAIT = {
    "name": "wait",
    "in": "query",
    "description": "Wait up to this many seconds for the job to finish.",
    "schema": {"type": "number", "minimum": 0, "maximum": MAX_WAIT_SECONDS},
}
FULL = boolean_query("full", "Include the params and the result's provenance.")
CARD = boolean_query(
    "card",
    "Write this job's result card (<name>.card.html), or not; "
    "without it, as `serve --card` or result_card says.",
)
RESUME = boolean_query(
    "resume", "Resume an interrupted workflow or an explicitly confirmed download."
)
OFFLINE = boolean_query("offline", "Restrict the rerun to offline operation.")
DOWNLOAD = boolean_query("download", "Confirm a new attempt to resume a download.")
LARGE_DOWNLOAD = boolean_query(
    "allow_large_download", "Confirm a bulk download in low network mode."
)
DOWNLOAD_PLAN = {
    "name": "plan",
    "in": "query",
    "schema": {"type": "string"},
    "description": "Approved public download plan returned by GET.",
}
NETWORK = {
    "name": "network",
    "in": "query",
    "schema": {"enum": ["low", "full"]},
    "description": "Current network mode for the approved public download.",
}
PLAN_RESPONSE = {
    "description": "Offline rerun or public download disclosure; no job is started.",
    "content": {
        "application/json": {
            "schema": {
                "anyOf": [
                    {"$ref": "#/components/schemas/OfflineRerun"},
                    {"$ref": "#/components/schemas/DownloadRerun"},
                ]
            }
        }
    },
}
INPUTS_HEADER = {
    "name": "X-WGSE-Job-Inputs",
    "in": "header",
    "description": "Set to 1 on authenticated loopback reads to include the job's recorded input paths.",
    "schema": {"type": "string", "enum": ["1"]},
}

LIST_RESPONSE = {
    "description": "The jobs (DetailedJobs with detail=1).",
    "content": {
        "application/json": {
            "schema": {
                "anyOf": [
                    {"$ref": "#/components/schemas/Jobs"},
                    {"$ref": "#/components/schemas/DetailedJobs"},
                ]
            }
        }
    },
}


def list_contract(errors: dict[str, Any]) -> dict[str, Any]:
    return {
        "get": {
            "operationId": "list_jobs",
            "summary": "List jobs; detail=1 adds progress and result summary",
            "parameters": [
                {"name": "status", "in": "query", "schema": {"type": "string"}},
                DETAIL,
                SOURCE,
                INPUTS_HEADER,
            ],
            "responses": {"200": LIST_RESPONSE, **errors},
        }
    }


def _require_local_history_removal(http: Handler, query: dict[str, list[str]]) -> None:
    if not http.server.loopback:
        raise RequestError(
            403,
            "job_history_local_only",
            "Removing job history requires a local server.",
        )
    if query or http._request_url().query:
        raise RequestError(
            400, "usage", "Job history removal does not accept query parameters."
        )


def remove_history_entry(
    http: Handler, match: re.Match[str], query: dict[str, list[str]]
) -> None:
    _require_local_history_removal(http, query)
    removed = http.server.manager.remove_history([match["id"]], strict=True)
    http._send_json(200, JobHistoryRemoved(removed=removed))


def remove_history_batch(
    http: Handler, match: re.Match[str], query: dict[str, list[str]]
) -> None:
    _require_local_history_removal(http, query)
    body = read_json_body(http)
    if not isinstance(body, dict) or not set(body) <= {"ids", "all_finished"}:
        raise RequestError(
            400,
            "usage",
            "Expected a JSON object with either 'ids' or 'all_finished': true.",
        )
    has_ids = "ids" in body
    has_all = "all_finished" in body
    if has_ids == has_all:
        raise RequestError(
            400,
            "usage",
            "Specify either a non-empty 'ids' list or 'all_finished': true.",
        )
    if has_all:
        if body["all_finished"] is not True:
            raise RequestError(
                400, "usage", "'all_finished' must be true when provided."
            )
        removed = http.server.manager.remove_history(all_finished=True)
    else:
        raw_ids = body["ids"]
        if not isinstance(raw_ids, list):
            raise RequestError(400, "usage", "'ids' must be a list of job IDs.")
        removed = http.server.manager.remove_history(raw_ids)
    http._send_json(200, JobHistoryRemoved(removed=removed))


def job_history_paths(
    job_id: dict[str, Any],
    response: Callable[[str, str], dict[str, Any]],
    errors: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    return {
        "/v1/job-history": {
            "get": {
                "operationId": "job_history_usage",
                "summary": "Saved job history usage and effective retention policy",
                "responses": {
                    "200": response("Job count, bytes and policy", "JobHistoryUsage"),
                    **errors(401),
                },
            }
        },
        "/v1/job-history/{id}": {
            "parameters": [job_id],
            "delete": {
                "operationId": "remove_job_history_entry",
                "summary": "Remove a finished job from history without deleting output files (local server only)",
                "responses": {
                    "200": response("Removed job history entry", "JobHistoryRemoved"),
                    **errors(400, 401, 403, 404, 409),
                },
            },
        },
        "/v1/job-history/remove": {
            "post": {
                "operationId": "remove_job_history_entries",
                "summary": "Remove finished jobs from history without deleting output files (local server only)",
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "oneOf": [
                                    {
                                        "type": "object",
                                        "properties": {
                                            "ids": {
                                                "type": "array",
                                                "minItems": 1,
                                                "maxItems": MAX_HISTORY_REMOVE_IDS,
                                                "items": {
                                                    "type": "string",
                                                    "minLength": 1,
                                                    "maxLength": MAX_JOB_ID_LENGTH,
                                                },
                                            }
                                        },
                                        "required": ["ids"],
                                        "additionalProperties": False,
                                    },
                                    {
                                        "type": "object",
                                        "properties": {"all_finished": {"const": True}},
                                        "required": ["all_finished"],
                                        "additionalProperties": False,
                                    },
                                ]
                            }
                        }
                    },
                },
                "responses": {
                    "200": response("Removed job history entries", "JobHistoryRemoved"),
                    **errors(400, 401, 403, 409, 411, 413, 415),
                },
            }
        },
    }

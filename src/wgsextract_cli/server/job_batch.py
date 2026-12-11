"""Admit an offline analysis batch in one HTTP request."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from . import job_api, online_only_approval, preflight
from .http_request import read_json_body
from .job_paths import DURABLE_BATCH_ANALYSES as OPERATIONS
from .job_queue import AnalysisBatch
from .operations import Operation, RequestError, find
from .preflight_callers import CALLER_OPERATIONS

if TYPE_CHECKING:
    from .http_api import Handler
    from .job_paths import Submission

PATH = "/v1/jobs/analysis-batch"
MAX_JOBS = 128


def _usage() -> RequestError:
    return RequestError(400, "usage", "Choose an analysis and 1–128 distinct jobs.")


def submit(handler: Handler, match: re.Match[str], query: dict[str, list[str]]) -> None:
    server = handler.server
    if not server.loopback:
        raise RequestError(
            403, "bad_host", "Analysis batches require the local job server."
        )
    body = read_json_body(handler)
    if (
        not set(query) <= {"allow_online_only", online_only_approval.QUERY}
        or not isinstance(body, dict)
        or set(body) not in ({"op", "jobs"}, {"jobs"})
    ):
        raise _usage()
    allow_online_only = job_api.flag(query, "allow_online_only")
    mixed = "op" not in body
    shared = body.get("op")
    requested = body["jobs"]
    if (
        (not mixed and shared not in OPERATIONS)
        or not isinstance(requested, list)
        or not 1 <= len(requested) <= MAX_JOBS
    ):
        raise _usage()
    manager = server.manager
    submissions: dict[str, tuple[Operation, Submission]] = {}
    fields = {"id", "op", "params"} if mixed else {"id", "params"}
    for entry in requested:
        if not isinstance(entry, dict) or set(entry) != fields:
            raise _usage()
        job_id, params = entry["id"], entry["params"]
        name = entry["op"] if mixed else shared
        if (
            not isinstance(job_id, str)
            or job_id in submissions
            or not isinstance(params, dict)
            or not isinstance(name, str)
            or (mixed and name not in CALLER_OPERATIONS and name not in OPERATIONS)
        ):
            raise _usage()
        op = find(name)
        manager.check_job_id(job_id)
        offline = {**params, "network": "off", "download": False}
        if mixed and not any(field.name == "download" for field in op.fields()):
            offline.pop("download")
        try:
            submission = manager.prepare_submission(
                op,
                offline,
                server.guard,
                allow_online_only=allow_online_only,
                batch_job_id=job_id,
                desktop_session=handler.desktop_session,
            )
            submission.require_valid()
            if mixed and name in CALLER_OPERATIONS:
                diagnostics = preflight.inspect_submission(
                    name, submission, server.guard, caller_checks=True
                ).diagnostics
                if issue := next(
                    (row for row in diagnostics if row["severity"] == "error"), None
                ):
                    raise RequestError(400, issue["code"], issue["message"])
        except RequestError as error:
            if not mixed:
                raise
            raise RequestError(error.status, error.code, f"{name}: {error}") from error
        submissions[job_id] = op, submission
    # One approval covers the online-only files and unconfirmed references
    # of all members, named together.
    # This union check binds the batch; the member checks below can't fail.
    members = [submission for _, submission in submissions.values()]
    approved = online_only_approval.require_online_only_approval(
        tuple(dict.fromkeys(path for member in members for path in member.online_only)),
        tuple(
            dict.fromkeys(
                path for member in members for path in member.unconfirmed_references
            )
        ),
        unconfirmed_annotations={
            path for member in members for path in member.unconfirmed_annotations
        },
        allow_online_only=allow_online_only,
        digest=job_api.online_only_digest(query),
    )

    batch = AnalysisBatch()
    admitted = []
    try:
        for position, (job_id, (op, submission)) in enumerate(submissions.items(), 1):
            manager.submit_prepared(
                op,
                submission,
                job_id=job_id,
                batch=batch,
                origin={
                    "surface": "batch",
                    "position": position,
                    "total": len(submissions),
                },
                approved_online_only=approved,
            )
            admitted.append(job_id)
    except Exception:
        for job_id in admitted:
            manager.cancel(job_id)
        raise
    manager.publish_batch(batch)
    handler._send_json(202, {"ids": admitted})


def contract(errors: dict[str, Any]) -> dict[str, Any]:
    job_id = {"type": "string", "format": "uuid"}

    def shape(*, mixed: bool) -> dict[str, Any]:
        fields: dict[str, Any] = {"id": job_id, "params": {"type": "object"}}
        properties: dict[str, Any] = {}
        if mixed:
            fields["op"] = {
                "type": "string",
                "enum": [*OPERATIONS, *sorted(CALLER_OPERATIONS)],
            }
        else:
            properties["op"] = {"type": "string", "enum": list(OPERATIONS)}
        properties["jobs"] = {
            "type": "array",
            "minItems": 1,
            "maxItems": MAX_JOBS,
            "items": {
                "type": "object",
                "required": list(fields),
                "additionalProperties": False,
                "properties": fields,
            },
        }
        return {
            "type": "object",
            "required": list(properties),
            "additionalProperties": False,
            "properties": properties,
        }

    return {
        "post": {
            "operationId": "submit_analysis_batch",
            "summary": "Queue a group of offline analyses together",
            "parameters": [job_api.ALLOW_ONLINE_ONLY, job_api.ONLINE_ONLY_DIGEST],
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {"oneOf": [shape(mixed=False), shape(mixed=True)]},
                    }
                },
            },
            "responses": {
                "202": {
                    "description": "All jobs admitted",
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "required": ["ids"],
                                "properties": {
                                    "ids": {"type": "array", "items": job_id}
                                },
                            },
                        },
                    },
                },
                **errors,
            },
        },
    }

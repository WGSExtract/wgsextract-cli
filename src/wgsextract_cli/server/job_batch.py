"""Admit an offline analysis batch in one HTTP request."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from .http_request import read_json_body
from .job_queue import AnalysisBatch
from .operations import RequestError, find

if TYPE_CHECKING:
    from .http_api import Handler
    from .job_paths import Submission

PATH = "/v1/jobs/analysis-batch"
OPERATIONS = ("lineage/mt-haplogroup", "lineage/y-haplogroup", "microarray")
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
    if query or not isinstance(body, dict) or set(body) != {"op", "jobs"}:
        raise _usage()
    name, requested = body["op"], body["jobs"]
    if (
        name not in OPERATIONS
        or not isinstance(requested, list)
        or not 1 <= len(requested) <= MAX_JOBS
    ):
        raise _usage()
    op = find(name)
    manager = server.manager
    submissions: dict[str, Submission] = {}
    for entry in requested:
        if not isinstance(entry, dict) or set(entry) != {"id", "params"}:
            raise _usage()
        job_id, params = entry["id"], entry["params"]
        if (
            not isinstance(job_id, str)
            or job_id in submissions
            or not isinstance(params, dict)
        ):
            raise _usage()
        manager.check_job_id(job_id)
        offline = {**params, "network": "off", "download": False}
        submission = manager.prepare_submission(op, offline, server.guard)
        submission.require_admissible()
        submissions[job_id] = submission

    batch = AnalysisBatch()
    admitted = []
    try:
        for job_id, submission in submissions.items():
            manager.submit_prepared(op, submission, job_id=job_id, batch=batch)
            admitted.append(job_id)
    except Exception:
        for job_id in admitted:
            manager.cancel(job_id)
        raise
    manager.publish_batch(batch)
    handler._send_json(202, {"ids": admitted})


def contract(errors: dict[str, Any]) -> dict[str, Any]:
    job_id = {"type": "string", "format": "uuid"}
    return {
        "post": {
            "operationId": "submit_analysis_batch",
            "summary": "Queue a group of offline analyses together",
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["op", "jobs"],
                            "additionalProperties": False,
                            "properties": {
                                "op": {"type": "string", "enum": list(OPERATIONS)},
                                "jobs": {
                                    "type": "array",
                                    "minItems": 1,
                                    "maxItems": MAX_JOBS,
                                    "items": {
                                        "type": "object",
                                        "required": ["id", "params"],
                                        "additionalProperties": False,
                                        "properties": {
                                            "id": job_id,
                                            "params": {"type": "object"},
                                        },
                                    },
                                },
                            },
                        },
                    },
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

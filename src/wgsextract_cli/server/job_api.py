"""Job listing and rerun options for the HTTP transport."""

from typing import Any

from wgsextract_cli.api._specs._server_bam import REMOVE

from .job_record import JobSnapshot, supports_step_resume
from .jobs import JobManager
from .operations import (
    REFERENCE_REMOVAL,
    PathGuard,
    RequestError,
    find,
    params_from_json,
)
from .transport import DetailedJobs, Jobs


def flag(query: dict[str, list[str]], name: str) -> bool:
    return query.get(name, ["0"])[-1].lower() in ("1", "true", "yes")


def list_jobs(manager: JobManager, query: dict[str, list[str]]) -> DetailedJobs | Jobs:
    status = query.get("status", [None])[-1]
    if flag(query, "detail"):
        return DetailedJobs(jobs=manager.details(status))
    return Jobs(jobs=manager.summaries(status))


def rerun(
    manager: JobManager, guard: PathGuard, job: JobSnapshot, query: dict[str, list[str]]
) -> JobSnapshot:
    if job.op in (REMOVE, REFERENCE_REMOVAL):
        raise RequestError(
            409,
            "confirmation_required",
            "Submit guarded removal with a fresh confirmation.",
        )
    if not job.done:
        raise RequestError(
            409, "active_job", "Wait for this job to finish before rerunning it."
        )
    op = find(job.op)
    values = job.params
    if flag(query, "resume"):
        if job.status != "interrupted" or not supports_step_resume(values):
            raise RequestError(
                409, "resume_unavailable", "This job does not support step resume."
            )
        values.update(restart=False, force_steps=[])
    if flag(query, "offline"):
        values["network"] = "off"
    params = guard.check(params_from_json(op, values))
    return manager.submit(op, op.request_values(params), card=job.card, rerun_of=job.id)


def boolean_query(name: str, description: str) -> dict[str, Any]:
    return {
        "name": name,
        "in": "query",
        "schema": {"type": "boolean"},
        "description": description,
    }


DETAIL = boolean_query(
    "detail", "Include progress, error and output and warning counts."
)
RESUME = boolean_query(
    "resume", "Resume an interrupted workflow without its force options."
)
OFFLINE = boolean_query("offline", "Restrict the rerun to offline operation.")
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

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
    resume = flag(query, "resume")
    offline = flag(query, "offline")
    download = flag(query, "download")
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
    elif download or flag(query, "allow_large_download"):
        raise RequestError(400, "usage", "This is not a dedicated download job.")
    elif resume:
        if job.status != "interrupted" or not supports_step_resume(values):
            raise RequestError(
                409, "resume_unavailable", "This job does not support step resume."
            )
        values.update(restart=False, force_steps=[])
    if offline:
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
RERUN_PARAMETERS = [
    boolean_query(
        "resume", "Resume an interrupted workflow or an explicitly confirmed download."
    ),
    boolean_query("offline", "Restrict the rerun to offline operation."),
    boolean_query("download", "Confirm a new attempt to resume a download."),
    boolean_query(
        "allow_large_download", "Confirm a bulk download in low network mode."
    ),
]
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

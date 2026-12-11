"""Prepare an offline alternate-output attempt from a saved job."""

import os
from pathlib import Path

from wgsextract_cli.api._network import DownloadParams

from . import preflight
from .job_paths import folder_key
from .job_record import JobSnapshot
from .jobs import JobManager
from .operation_lookup import find
from .request_paths import PathGuard
from .request_validation import RequestError
from .transport import Estimate, Job

_REDIRECTABLE = frozenset({"reads/align", "reads/realign", "reads/sort", "microarray"})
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


def _check_destination(guard: PathGuard, original: str, requested: str) -> str:
    original = os.path.expanduser(original)
    guard.check_path("original outdir", original)
    guard.check_path("outdir", requested)
    destination = os.path.realpath(os.path.expanduser(requested))
    guard.check_path("outdir", destination)
    # samefile also detects aliases that differ only by case on case-insensitive
    # filesystems where normcase is a no-op (such as default macOS volumes).
    same = folder_key(original) == os.path.normcase(destination)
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
    # An empty or new folder cannot contain a file linking back to the original.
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


def alternate_output(
    manager: JobManager,
    guard: PathGuard,
    job: JobSnapshot,
    body: object,
    *,
    check: bool,
    job_id: str | None,
    allow_online_only: bool = False,
    online_only_digest: str | None = None,
) -> tuple[int, Estimate | Job]:
    if (
        job.status not in {"failed", "interrupted"}
        or job.is_download
        or job.op not in _REDIRECTABLE
    ):
        raise RequestError(
            409,
            "alternate_output_unavailable",
            "This job cannot change its output folder.",
        )
    if (
        not isinstance(body, dict)
        or set(body) != {"outdir"}
        or not isinstance(outdir := body["outdir"], str)
        or not outdir
    ):
        raise RequestError(400, "usage", "Expected an object with an output folder.")
    if not check:
        if job_id is None:
            raise RequestError(
                400, "invalid_job_id", "Supply X-WGSE-Job-ID for the new attempt."
            )
        manager.check_job_id(job_id)
    op = find(job.op)
    saved = job.params
    original = saved.get("outdir")
    if not isinstance(original, str) or not original:
        raise RequestError(
            409, "original_output_unknown", "The original output folder is unknown."
        )
    destination = _check_destination(guard, original, outdir)
    values = {key: value for key, value in saved.items() if key not in _RESET}
    values.update(outdir=destination, network="off", allow_large_download=False)
    if issubclass(op.params, DownloadParams):
        values["download"] = False
    if check:
        return 200, preflight.estimate(
            {"op": job.op, "params": values},
            guard,
            manager,
            rerun=True,
        )
    return 202, manager.submit(
        op,
        values,
        guard=guard,
        job_id=job_id,
        rerun_of=job.id,
        origin=job.origin,
        allow_online_only=allow_online_only,
        online_only_digest=online_only_digest,
    ).view()

"""Describe a retry without starting work or contacting a download source."""

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

from wgsextract_cli.api._params import Params, with_config_defaults
from wgsextract_cli.api._specs.examples import ExampleGenomeDownloadParams
from wgsextract_cli.api._specs.ref import RefLibraryParams
from wgsextract_cli.core.online_only import local_reads_only
from wgsextract_cli.core.ref_library.assets import reference_genomes_dir
from wgsextract_cli.core.resource_mirrors import (
    is_staging_link,
    mirror_for,
    mirror_staging_paths,
)
from wgsextract_cli.core.utils import WGSExtractError

from .analysis_downloads import (
    analysis_files,
    analysis_licences,
    analysis_transfer_size,
    can_review,
)
from .catalog_sizes import catalog_sizes, transfer_bytes
from .job_paths import online_only_input_entries
from .job_record import JobSnapshot
from .online_only_approval import require_online_only_approval
from .operation_specs import find_spec as find
from .operation_specs import job_deletes_data
from .path_guard import (
    PathGuard,
    RequestError,
    params_from_json,
)
from .reference_checksum_paths import CHECKSUM_OPERATIONS
from .reference_resources import (
    resource_download_files,
    resource_extra_folders,
    resource_licences,
    resource_transfer_size,
)
from .transport import DownloadRerun, OfflineRerun


def describe_rerun(
    job: JobSnapshot,
    guard: PathGuard,
    *,
    review: bool = False,
    allow_online_only: bool = False,
    online_only_digest: str | None = None,
) -> DownloadRerun | OfflineRerun:
    check_finished(job)
    values = find(job.op).without_retired(job.params)
    if not job.is_download:
        if review:
            if job.status not in {"failed", "interrupted"} or not can_review(
                job.op, values
            ):
                raise _original_tool()
            return public_download_plan(params_from_json(find(job.op), values), guard)
        if job.op in CHECKSUM_OPERATIONS or job.op in {
            "ancestry/admixture",
            "health/pgs",
        }:
            offline_values = {**values, "network": "off"}
            if "download" in values or job.op in {"ancestry/admixture", "health/pgs"}:
                offline_values["download"] = False
            _check_online_only(
                job.op,
                offline_values,
                guard,
                allow_online_only=allow_online_only,
                digest=online_only_digest,
            )
        return OfflineRerun(kind="offline")
    if (
        job.status not in {"cancelled", "interrupted", "failed"}
        or not job.started
        or values.get("network") == "off"
        or values.get("force")
    ):
        raise _original_tool()
    if job.op in CHECKSUM_OPERATIONS:
        _check_online_only(
            job.op,
            values,
            guard,
            allow_online_only=allow_online_only,
            digest=online_only_digest,
        )
    return public_download_plan(params_from_json(find(job.op), values), guard)


def _check_online_only(
    op: str,
    values: dict[str, object],
    guard: PathGuard,
    *,
    allow_online_only: bool = False,
    digest: str | None = None,
) -> None:
    params = with_config_defaults(params_from_json(find(op), values))
    inputs = online_only_input_entries(op, params, values, guard)
    require_online_only_approval(
        tuple(path for _, path in inputs.entries),
        inputs.unconfirmed_references,
        unconfirmed_annotations=inputs.unconfirmed_annotations,
        allow_online_only=allow_online_only,
        digest=digest,
    )


@local_reads_only()
def public_download_plan(
    params: Params,
    guard: PathGuard,
    *,
    unavailable: Callable[[], RequestError] | None = None,
) -> DownloadRerun:
    on_unavailable = unavailable or _original_tool
    params = guard.check(params)
    try:
        analysis = analysis_files(params)
        files = analysis or catalog_files(params)
        if not files:
            raise on_unavailable()
        for source, destination in files:
            guard.check_path("download destination", destination)
            for suffix in (".partial", ".partial.source", ".partial.segments"):
                guard.check_path("download staging", Path(f"{destination}{suffix}"))
            _check_mirror_staging(guard, source, destination)
        extra_folders = [folder.resolve() for folder in resource_extra_folders(params)]
        for folder in extra_folders:
            guard.check_path("download destination", folder)
        destinations = [path.resolve() for _, path in files]
        folders = sorted(
            {
                *(str(path.parent) for path in destinations),
                *(str(folder) for folder in extra_folders),
            }
        )
        sources = [[source, *_mirror_sources(source)] for source, _ in files]
        origins = {_origin(source) for group in sources for source in group}
        github = any(
            url.scheme == "https"
            and url.hostname == "github.com"
            and url.port in {None, 443}
            for url in map(urlsplit, origins)
        )
    except (WGSExtractError, ValueError):
        raise on_unavailable() from None
    if github:
        # The release downloader verifies metadata and follows the release CDN.
        origins.update(
            ["https://api.github.com", "https://release-assets.githubusercontent.com"]
        )
    # Use only offline metadata. A reference can fall back to another mirror.
    if analysis:
        ref_root = getattr(params, "ref", None)
        sizes = catalog_sizes(
            ref_root if isinstance(ref_root, Path) and ref_root.is_dir() else None,
            guard,
        )
        size = analysis_transfer_size(params, files, sizes)
        licences = analysis_licences(params)
    else:
        size = resource_transfer_size(params, files)
        licences = resource_licences(params, files)
    selection: object = None
    if isinstance(params, RefLibraryParams):
        selection = params.install
        size = transfer_bytes(
            [source for source, _ in files], catalog_sizes(params.library(), guard)
        )
    if isinstance(params, ExampleGenomeDownloadParams):
        selection = (
            params.example_ids,
            params.tag,
            params.all,
            params.method,
            str(params.aspera_key) if params.aspera_key else None,
            params.force,
        )
    signature = json.dumps(
        [
            params.COMMAND,
            selection,
            sources,
            [str(path) for path in destinations],
            folders,
            sorted(origins),
            size,
        ]
    )
    plan_doc = DownloadRerun(
        kind="public-download",
        plan=hashlib.sha256(signature.encode()).hexdigest(),
        origins=sorted(origins),
        files=sorted({path.name for _, path in files}),
        folders=folders,
        download_bytes=size,
    )
    if licences:
        plan_doc["licences"] = licences
    return plan_doc


def _check_mirror_staging(guard: PathGuard, source: str, destination: Path) -> None:
    """A mirror resumes by truncating its staged files, so refuse links there."""
    entry = mirror_for(source)
    if entry is None:
        return
    for path in mirror_staging_paths(entry, Path(f"{destination}.mirror")):
        guard.check_path("download staging", path)
        if is_staging_link(path):
            raise RequestError(
                403,
                "path_not_allowed",
                f"'download staging': {path} must not be a symbolic link.",
            )


def check_finished(job: JobSnapshot) -> None:
    if job_deletes_data(job.op, job.params):
        raise RequestError(
            409,
            "confirmation_required",
            "Submit guarded removal with a fresh confirmation.",
        )
    if not job.done:
        raise RequestError(
            409, "active_job", "Wait for this job to finish before rerunning it."
        )


def catalog_files(params: Params) -> list[tuple[str, Path]]:
    if isinstance(params, RefLibraryParams) and params.install:
        from wgsextract_cli.core.ref_library.catalog import library_mirrors

        destination = Path(reference_genomes_dir(params.library()))
        return [
            (mirror["url"], destination / mirror["final"])
            for mirror in library_mirrors(params.install)
        ]
    if isinstance(params, ExampleGenomeDownloadParams):
        from wgsextract_cli.commands.examples import catalog_download_plan

        return catalog_download_plan(params)
    return resource_download_files(params)


def _mirror_sources(source: str) -> list[str]:
    entry = mirror_for(source)
    return [part["url"] for part in entry["parts"]] if entry else []


def _origin(source: str) -> str:
    url = urlsplit(source)
    if (
        url.scheme not in {"http", "https", "fasp"}
        or not url.netloc
        or url.username is not None
        or url.password is not None
        or url.query
        or url.fragment
    ):
        raise ValueError("Not a public HTTP resource URL")
    return f"{url.scheme}://{url.netloc.lower()}"


def _original_tool() -> RequestError:
    return RequestError(
        409,
        "job_rerun_original_tool",
        "Open the original tool to review and authorize this operation again.",
    )

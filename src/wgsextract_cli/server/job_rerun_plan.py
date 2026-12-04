"""Describe a retry without starting work or contacting a download source."""

import hashlib
import json
from pathlib import Path
from urllib.parse import urlsplit

from wgsextract_cli.api._params import Params
from wgsextract_cli.api._specs._server_bam import REMOVE
from wgsextract_cli.api._specs.examples import ExampleGenomeDownloadParams
from wgsextract_cli.api._specs.ref import RefLibraryParams
from wgsextract_cli.core.ref_library.assets import reference_genomes_dir
from wgsextract_cli.core.ref_library.remote_sizes import CACHE_FILE, cached_sizes
from wgsextract_cli.core.resource_mirrors import mirror_for
from wgsextract_cli.core.utils import WGSExtractError

from .job_record import JobSnapshot
from .operations import (
    REFERENCE_REMOVAL,
    PathGuard,
    RequestError,
    find,
    params_from_json,
)
from .transport import DownloadRerun, OfflineRerun


def describe_rerun(job: JobSnapshot, guard: PathGuard) -> DownloadRerun | OfflineRerun:
    check_finished(job)
    values = job.params
    if not job.is_download:
        # A manual resubmission must perform any operation-specific disclosure.
        if values.get("download") and values.get("network") != "off":
            raise _original_tool()
        return OfflineRerun(kind="offline")
    if (
        job.status not in {"cancelled", "interrupted", "failed"}
        or not job.started
        or values.get("network") == "off"
        or values.get("force")
    ):
        raise _original_tool()
    return public_download_plan(params_from_json(find(job.op), values), guard)


def public_download_plan(params: Params, guard: PathGuard) -> DownloadRerun:
    params = guard.check(params)
    try:
        files = _catalog_files(params)
        if not files:
            raise _original_tool()
        for _, destination in files:
            guard.check_path("download destination", destination)
        destinations = [path.resolve() for _, path in files]
        sources = [[source, *_mirror_sources(source)] for source, _ in files]
        origins = {_origin(source) for group in sources for source in group}
    except (WGSExtractError, ValueError):
        raise _original_tool() from None
    if "https://github.com" in origins:
        # The release downloader verifies metadata and follows the release CDN.
        origins.update(
            ["https://api.github.com", "https://release-assets.githubusercontent.com"]
        )
    # Use only offline metadata. A reference can fall back to another mirror.
    size = None
    selection: str | tuple[str, ...] | None = None
    if isinstance(params, RefLibraryParams):
        selection = params.install
        size = _cached_size(Path(params.library()), files, guard)
    if isinstance(params, ExampleGenomeDownloadParams):
        selection = params.example_ids
    signature = json.dumps(
        [
            params.COMMAND,
            selection,
            sources,
            [str(path) for path in destinations],
            sorted(origins),
            size,
        ]
    )
    return DownloadRerun(
        kind="public-download",
        plan=hashlib.sha256(signature.encode()).hexdigest(),
        origins=sorted(origins),
        files=sorted({path.name for _, path in files}),
        folders=sorted({str(path.parent) for path in destinations}),
        download_bytes=size,
    )


def _cached_size(
    library: Path, files: list[tuple[str, Path]], guard: PathGuard
) -> int | None:
    cache = library / CACHE_FILE
    try:
        guard.check_path("download size cache", cache)
        if not cache.is_file():
            return None
    except (OSError, RequestError):
        return None
    sizes = cached_sizes(library)
    if not all(source in sizes for source, _ in files):
        return None
    return max(sizes[source] for source, _ in files)


def check_finished(job: JobSnapshot) -> None:
    if job.op in {REMOVE, REFERENCE_REMOVAL}:
        raise RequestError(
            409,
            "confirmation_required",
            "Submit guarded removal with a fresh confirmation.",
        )
    if not job.done:
        raise RequestError(
            409, "active_job", "Wait for this job to finish before rerunning it."
        )


def _catalog_files(params: Params) -> list[tuple[str, Path]]:
    if isinstance(params, RefLibraryParams) and params.install:
        from wgsextract_cli.commands.ref.library_commands import library_mirrors

        destination = Path(reference_genomes_dir(params.library()))
        return [
            (mirror["url"], destination / mirror["final"])
            for mirror in library_mirrors(params.install)
        ]
    if isinstance(params, ExampleGenomeDownloadParams):
        from wgsextract_cli.commands.examples import http_download_plan

        return http_download_plan(params)
    raise _original_tool()


def _mirror_sources(source: str) -> list[str]:
    entry = mirror_for(source)
    return [part["url"] for part in entry["parts"]] if entry else []


def _origin(source: str) -> str:
    url = urlsplit(source)
    if (
        url.scheme not in {"http", "https"}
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

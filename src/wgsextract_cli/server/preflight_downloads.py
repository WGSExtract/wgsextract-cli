"""Use local catalog data to size operations and prerequisite transfers."""

from pathlib import Path

from wgsextract_cli.api._params import Params
from wgsextract_cli.api._ref_resources import RefGtexParams
from wgsextract_cli.api._specs.examples import ExampleGenomeDownloadParams
from wgsextract_cli.api._specs.ref import RefLibraryParams
from wgsextract_cli.core import annotation_resources, gtex_data, read_scope
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.ref_library.assets import configured_reference_library
from wgsextract_cli.core.ref_library.catalog import get_genome_status
from wgsextract_cli.core.resource_releases import pinned_resource
from wgsextract_cli.core.utils import WGSExtractError

from .catalog_sizes import catalog_sizes, transfer_bytes
from .job_rerun_plan import catalog_files
from .operations import PathGuard, RequestError
from .preflight_analysis_data import Asset


def estimate_downloads(
    params: Params, guard: PathGuard, prerequisites: set[Asset], *, installer: bool
) -> int | None:
    root = configured_reference_library(settings)
    if installer:
        library = getattr(params, "library", None)
        if library is not None:
            root = library()
        try:
            with read_scope.limited_to(guard.allows):
                assets = _installer_assets(params, root, guard)
        except (WGSExtractError, OSError, RequestError, ValueError):
            return None
        if assets is None:
            return None
        prerequisites = prerequisites | assets
    elif not prerequisites:
        return None
    sizes = catalog_sizes(root, guard)
    total = 0
    for asset in prerequisites:
        size = transfer_bytes(asset.urls, sizes)
        if size is None:
            return None
        total += size
    return total if total <= 2**53 - 1 else None


def _installer_assets(
    params: Params, root: str | Path, guard: PathGuard
) -> set[Asset] | None:
    if isinstance(params, (RefLibraryParams, ExampleGenomeDownloadParams)):
        files = catalog_files(params)
        for _, destination in files:
            guard.check_path("download destination", destination)
        if isinstance(params, RefLibraryParams):
            if not files:
                return None
            destination = files[0][1]
            if get_genome_status(destination.name, str(root)) == "installed":
                return set()
            return {Asset(destination.name, tuple(url for url, _ in files))}
        return {
            Asset(str(path), (url,))
            for url, path in files
            if params.force or not path.is_file()
        }
    if isinstance(params, RefGtexParams):
        release = pinned_resource(gtex_data.resource(params.pairs), gtex_data.BUILD)
        return {Asset(params.COMMAND, (release["upstream_url"],))}
    urls = annotation_resources.annotation_download_urls(params.COMMAND, str(root))
    return {Asset(url, (url,)) for url in urls} if urls is not None else None

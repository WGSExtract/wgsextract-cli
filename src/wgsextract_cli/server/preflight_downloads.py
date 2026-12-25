"""Use local catalog data to size operations and prerequisite transfers."""

import stat
from functools import cache
from pathlib import Path

from wgsextract_cli.api._params import Params
from wgsextract_cli.api._specs.data import DataGetParams
from wgsextract_cli.api._specs.library import LibraryExamplesGetParams
from wgsextract_cli.api._specs.ref import RefGetParams
from wgsextract_cli.core import annotation_resources, gtex_data, online_only, read_scope
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.ref_library.assets import configured_reference_library
from wgsextract_cli.core.ref_library.catalog import get_genome_status
from wgsextract_cli.core.resource_releases import pinned_resource
from wgsextract_cli.core.utils import WGSExtractError

from .catalog_sizes import catalog_sizes, transfer_bytes
from .job_rerun_plan import _ref_get_sidecar_pin, catalog_files
from .path_guard import PathGuard, RequestError
from .preflight_analysis_data import Asset


def estimate_downloads(
    params: Params, guard: PathGuard, prerequisites: set[Asset], *, installer: bool
) -> int | None:
    root = configured_reference_library(settings)
    extra_sizes: dict[str, int] = {}
    if installer:
        library = getattr(params, "library", None)
        if library is not None:
            root = library()
        try:
            with read_scope.limited_to(guard.allows):
                assets = _installer_assets(params, root, guard, extra_sizes)
        except (WGSExtractError, OSError, RequestError, ValueError):
            return None
        if assets is None:
            return None
        prerequisites = prerequisites | assets
    elif not prerequisites:
        return None

    @cache
    def sizes(root: str | Path) -> dict[str, int]:
        return {**catalog_sizes(root, guard), **extra_sizes}

    total = 0
    for asset in prerequisites:
        size = transfer_bytes(asset.urls, sizes(asset.cache_root or root))
        if size is None:
            return None
        total += size
    return total if total <= 2**53 - 1 else None


def _installer_assets(
    params: Params,
    root: str | Path,
    guard: PathGuard,
    extra_sizes: dict[str, int],
) -> set[Asset] | None:
    if isinstance(params, RefGetParams) or (
        isinstance(params, LibraryExamplesGetParams) and not params.test_genome
    ):
        files = catalog_files(params)
        for _, destination in files:
            guard.check_path("download destination", destination)
        if isinstance(params, RefGetParams):
            if not files:
                return None
            destination = files[0][1]
            if get_genome_status(destination.name, str(root)) == "installed":
                return set()
            assets = {Asset(destination.name, tuple(url for url, _ in files))}
            sidecar_pin = _ref_get_sidecar_pin(params)
            if sidecar_pin is not None:
                if sidecar_pin.size is not None:
                    extra_sizes[sidecar_pin.url] = sidecar_pin.size
                assets.add(
                    Asset(f"{destination.name}.sidecars.tar.gz", (sidecar_pin.url,))
                )
            return assets
        return {
            Asset(str(path), (url,))
            for url, path in files
            if params.force or not path.is_file()
        }
    if isinstance(params, DataGetParams):
        if params.dataset == "gtex":
            return _gtex_assets(params, str(root))
        urls = annotation_resources.annotation_download_urls(params.dataset, str(root))
        return {Asset(url, (url,)) for url in urls} if urls is not None else None
    return None


def _gtex_assets(params: DataGetParams, root: str) -> set[Asset] | None:
    table = gtex_data.path(root, params.pairs)
    gtex_data.require_allowed(table)
    receipt_path = gtex_data.receipt_path(table)
    if not (online_only.may_read(table) and online_only.may_read(receipt_path)):
        return None
    try:
        db = table.stat()
        receipt = receipt_path.stat()
    except FileNotFoundError:
        release = pinned_resource(gtex_data.resource(params.pairs), gtex_data.BUILD)
        return {Asset(params.COMMAND, (release["upstream_url"],))}
    # Inspect the receipt and schema without hashing the installed database.
    if (
        stat.S_ISREG(db.st_mode)
        and stat.S_ISREG(receipt.st_mode)
        and receipt.st_size <= 16 << 10
        and gtex_data.installed(table, pairs=params.pairs)
    ):
        return set()
    return None

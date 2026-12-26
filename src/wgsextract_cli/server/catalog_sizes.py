"""Transfer sizes from bounded local metadata, without probing upstream."""

import stat
from collections.abc import Collection, Mapping
from functools import cache
from pathlib import Path

from wgsextract_cli.core import online_only, prebuilt_indexes
from wgsextract_cli.core.folder_scope import FolderScope
from wgsextract_cli.core.ref_library.catalog import PINNED_GENOME_SIZES
from wgsextract_cli.core.ref_library.remote_sizes import CACHE_FILE, cached_sizes
from wgsextract_cli.core.resource_mirrors import resources

MAX_SAFE_INT = 2**53 - 1


def catalog_sizes(root: str | Path | None, scope: FolderScope) -> dict[str, int]:
    if not root:
        return {}
    cache_path = Path(root) / CACHE_FILE
    try:
        if (
            scope.allows(cache_path)
            and stat.S_ISREG(cache_path.lstat().st_mode)
            and online_only.may_read(cache_path)
        ):
            return cached_sizes(Path(root), limit=256 << 10)
    except OSError:
        pass
    return {}


@cache
def _pinned_resource_sizes() -> dict[str, int]:
    """Exact offline byte sizes for hash- or archive-pinned public assets."""
    from wgsextract_cli.api._specs._examples_catalog import PINNED_EXAMPLE_FILE_SIZES
    from wgsextract_cli.core import (
        aadr_resources,
        cytobands,
        dbsnp_paths,
        haplogrep_trees,
        pgs_reference,
        regulatory_data,
    )

    return {
        **PINNED_GENOME_SIZES,
        **PINNED_EXAMPLE_FILE_SIZES,
        **cytobands.CYTOBAND_SIZES,
        **dbsnp_paths.DBSNP_SIZES,
        **{t["url"]: t["size"] for t in haplogrep_trees.MANIFEST["trees"].values()},
        aadr_resources.AADR_2M_URL: aadr_resources.AADR_2M_SIZE,
        pgs_reference.URL: pgs_reference.SIZE,
        regulatory_data.URL: regulatory_data.SIZE,
    }


def _valid_size(value: object) -> int | None:
    return value if type(value) is int and 0 < value <= MAX_SAFE_INT else None


def _known_size(url: str, sizes: Mapping[str, int]) -> int | None:
    resource = resources().get(url, {})
    for candidate in (
        sizes.get(url),
        resource.get("size"),
        resource.get("upstream_size_at_audit"),
        _pinned_resource_sizes().get(url),
        prebuilt_indexes.pinned_sidecar_sizes().get(url),
        prebuilt_indexes.pinned_dbsnp_sqlite_sizes().get(url),
    ):
        valid = _valid_size(candidate)
        if valid is not None:
            return valid
    return None


def transfer_bytes(urls: Collection[str], sizes: Mapping[str, int]) -> int | None:
    """Size one asset from its known mirror sizes, without probing upstream."""
    known = [size for url in urls if (size := _known_size(url, sizes)) is not None]
    return max(known, default=None)

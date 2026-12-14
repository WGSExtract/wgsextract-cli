"""Transfer sizes from bounded local metadata, without probing upstream."""

import stat
from collections.abc import Collection
from pathlib import Path

from wgsextract_cli.core import online_only
from wgsextract_cli.core.folder_scope import FolderScope
from wgsextract_cli.core.ref_library.remote_sizes import CACHE_FILE, cached_sizes
from wgsextract_cli.core.resource_mirrors import resources


def catalog_sizes(root: str | Path | None, scope: FolderScope) -> dict[str, int]:
    if not root:
        return {}
    cache = Path(root) / CACHE_FILE
    try:
        if (
            scope.allows(cache)
            and stat.S_ISREG(cache.lstat().st_mode)
            and online_only.may_read(cache)
        ):
            return cached_sizes(Path(root), limit=256 << 10)
    except OSError:
        pass
    return {}


def transfer_bytes(urls: Collection[str], sizes: dict[str, int]) -> int | None:
    """Size one asset with alternative mirrors, if all alternatives are sized."""
    known = []
    for url in urls:
        resource = resources().get(url, {})
        size = (
            sizes.get(url)
            or resource.get("size")
            or resource.get("upstream_size_at_audit")
        )
        if type(size) is not int or not 0 < size <= 2**53 - 1:
            return None
        known.append(size)
    return max(known, default=None)

"""Shared VEP cache-path and engine parameter helpers."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from wgsextract_cli.core.paths import PathInput

from ._params import param


def vep_cache_root(vep_cache: PathInput | None, ref: PathInput | None) -> str:
    """Use the explicit, configured, reference library, or default cache."""
    from wgsextract_cli.core.config import settings
    from wgsextract_cli.core.paths import expand_path
    from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary

    cache_root = vep_cache or settings.get("vep_cache_directory")
    if cache_root:
        return expand_path(cache_root)
    lib = ReferenceLibrary(ref, skip_full_search=True)
    if lib.root and Path(lib.root).is_dir():
        return str(Path(lib.root, "vep"))
    return expand_path("~/.vep")


def engine_param() -> Any:
    return param(
        None,
        help="VEP engine: 'vep-rs' (default) or 'ensembl' (Linux/macOS); separate caches.",
        doc="VEP engine ('vep-rs' or 'ensembl'; default: config vep_engine or 'vep-rs').",
        choices=("ensembl", "vep-rs"),
        config_key="vep_engine",
    )

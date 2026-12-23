"""Give back what a finished test module holds.

A pytest worker lives for the whole run, so data that a module caches for its
own tests would otherwise stay in memory until the last test (#2977).
"""

from __future__ import annotations

import functools
import sys
from types import ModuleType


def release_module_caches(module: ModuleType) -> None:
    """Empty the memo functions and ``*_CACHE`` dictionaries ``module`` defines."""
    for name, value in vars(module).items():
        if isinstance(value, functools._lru_cache_wrapper):
            if value.__module__ == module.__name__:
                value.cache_clear()
        elif name.endswith("_CACHE") and isinstance(value, dict):
            value.clear()


# Reference data that commands keep for one process: 40-60 MB per genome build
# for the gene annotation, and test-sized but file-keyed ancestry and PGS panels.
_PRODUCT_DATA = (
    ("wgsextract_cli.core.panel", "load_annotations"),
    ("wgsextract_cli.core.ancestry_reference", "_load"),
    ("wgsextract_cli.core.ancestry_reference", "_load_regions"),
    ("wgsextract_cli.core.ancestry_reference", "_load_painting"),
    ("wgsextract_cli.core.pgs_reference", "_load"),
)


def release_product_data() -> None:
    """Drop the product's largest in-memory reference data, if any was loaded."""
    for module, name in _PRODUCT_DATA:
        if module in sys.modules:
            getattr(sys.modules[module], name).cache_clear()

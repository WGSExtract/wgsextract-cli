"""Give back what a finished test module holds.

A pytest worker lives for the whole run, so data that a module caches for its
own tests would otherwise stay in memory until the last test (#2977).
"""

from __future__ import annotations

import functools
import sys
from types import ModuleType
from typing import Any

_MODULE_CACHES: dict[str, list[dict[Any, Any]]] = {}


def module_cache(owner: str) -> dict[Any, Any]:
    """An empty dictionary that is emptied when the module ``owner`` finishes.

    Call it as ``module_cache(__name__)``. A dictionary doesn't know its module,
    and other modules may import it, so ownership has to be stated.
    """
    cache: dict[Any, Any] = {}
    _MODULE_CACHES.setdefault(owner, []).append(cache)
    return cache


def release_module_caches(module: ModuleType) -> None:
    """Empty the memo functions and registered dictionaries ``module`` defines."""
    for value in vars(module).values():
        if (
            isinstance(value, functools._lru_cache_wrapper)
            and value.__module__ == module.__name__
        ):
            value.cache_clear()
    for cache in _MODULE_CACHES.get(module.__name__, ()):
        cache.clear()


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

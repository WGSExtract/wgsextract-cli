"""Give back what a finished test module holds.

A pytest worker lives for the whole run, so data that a module caches for its
own tests would otherwise stay in memory until the last test (#2977).
"""

from __future__ import annotations

import functools
from types import ModuleType

from wgsextract_cli.core._reference_memory import release_reference_caches


def release_module_caches(module: ModuleType) -> None:
    """Empty the memo functions and annotated ``*_CACHE`` dictionaries of ``module``.

    A dictionary doesn't know its module, and other modules may import it. Python
    records an annotation only in the module that makes it, so an imported
    dictionary is left alone.
    """
    annotated = getattr(module, "__annotations__", {})
    for name, value in vars(module).items():
        if isinstance(value, functools._lru_cache_wrapper):
            if value.__module__ == module.__name__:
                value.cache_clear()
        elif name.endswith("_CACHE") and name in annotated and isinstance(value, dict):
            value.clear()


def release_product_data() -> None:
    """Drop the product's largest in-memory reference data, if any was loaded.

    That is 40-60 MB per genome build for the gene annotation, and test-sized but
    file-keyed ancestry and PGS panels. ``conftest`` imports this module, so naming
    their modules here would make every test depend on them.
    """
    release_reference_caches()

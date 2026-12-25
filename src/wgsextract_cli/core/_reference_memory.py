"""Registry of the caches that keep large reference data for one process.

The module that owns a cache registers it here, so a long-lived process can drop
whatever was loaded without importing, or depending on, any of the owners.
"""

from __future__ import annotations

from functools import _lru_cache_wrapper
from typing import Any

_CACHES: list[_lru_cache_wrapper[Any]] = []


def large_reference_cache[T](cached: _lru_cache_wrapper[T]) -> _lru_cache_wrapper[T]:
    """Decorate a memoized loader to have ``release_reference_caches`` empty it."""
    _CACHES.append(cached)
    return cached


def release_reference_caches() -> None:
    """Drop the reference data loaded so far; the next use loads it again."""
    for cached in _CACHES:
        cached.cache_clear()

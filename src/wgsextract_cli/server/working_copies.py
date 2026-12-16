"""Local HTTP access to server-managed working copies."""

import logging
import threading
from pathlib import Path

from wgsextract_cli.core.config import scoped_config
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.core.working_copies import (
    WorkingCopyOverrides,
    working_copy_caches,
    working_copy_options,
    working_copy_policy,
)

from .path_guard import PathGuard, RequestError
from .transport import WorkingCopies, WorkingCopyRemoved, WorkingCopyView


def inventory(
    config: Path | None,
    guard: PathGuard,
    overrides: WorkingCopyOverrides,
    *,
    workspace_dir: Path | None = None,
) -> WorkingCopies:
    with (
        scoped_config(config, workspace_dir=workspace_dir),
        working_copy_options(**overrides),
    ):
        policy = working_copy_policy()
        copies: list[WorkingCopyView] = []
        seen: set[str] = set()
        for cache in working_copy_caches():
            for entry in cache.inventory():
                if entry.id in seen or not guard.allows(entry.source):
                    continue
                seen.add(entry.id)
                copies.append(
                    {
                        "id": entry.id,
                        "source": entry.source,
                        "bytes": entry.size_bytes,
                        "last_used": entry.last_used,
                        "in_use": entry.in_use,
                    }
                )
        return {
            "mode": policy.working_copies,
            "idle_hours": policy.working_copy_idle_hours,
            "max_size_gib": policy.working_copy_max_size,
            "copies": sorted(copies, key=lambda copy: copy["last_used"], reverse=True),
        }


def remove(
    config: Path | None,
    guard: PathGuard,
    key: str,
    overrides: WorkingCopyOverrides,
    *,
    workspace_dir: Path | None = None,
) -> WorkingCopyRemoved:
    with (
        scoped_config(config, workspace_dir=workspace_dir),
        working_copy_options(**overrides),
    ):
        matched = []
        for cache in working_copy_caches():
            for entry in cache.inventory():
                if entry.id == key and guard.allows(entry.source):
                    if entry.in_use:
                        raise RequestError(
                            409, "working_copy_busy", "Working copy is in use."
                        )
                    matched.append(cache)
        if not matched:
            raise RequestError(404, "not_found", "Working copy not found.")
        for cache in matched:
            if cache.remove(key) == "busy":
                raise RequestError(409, "working_copy_busy", "Working copy is in use.")
    return {"removed": True}


class CacheJanitor:
    def __init__(self, config: Path | None, overrides: WorkingCopyOverrides) -> None:
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._maintain, args=(config, overrides), daemon=True
        )
        self._thread.start()

    def _maintain(self, config: Path | None, overrides: WorkingCopyOverrides) -> None:
        while not self._stop.is_set():
            try:
                with scoped_config(config), working_copy_options(**overrides):
                    for cache in working_copy_caches():
                        cache.inventory()
            except (OSError, ValueError, WGSExtractError):
                logging.debug("Working-copy maintenance unavailable", exc_info=True)
            self._stop.wait(60)

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=1)

"""Read-only loader for the local ``assets/resource_mirrors.json`` catalog."""

from __future__ import annotations

import json
import sys
from functools import cache
from pathlib import Path
from typing import Any

MANIFEST = Path(__file__).parents[1] / "assets" / "resource_mirrors.json"


@cache
def _load_manifest(manifest: Path) -> dict[str, dict[str, Any]]:
    """Load local pins from ``manifest``; never reaches the network."""
    data = json.loads(manifest.read_text(encoding="utf-8"))
    return {entry["upstream_url"]: entry for entry in data["resources"]}


def _active_manifest() -> Path:
    """Read live ``resource_mirrors.MANIFEST`` if already loaded, without importing it."""
    loaded = sys.modules.get(f"{__package__}.resource_mirrors")
    if loaded is None:
        return MANIFEST
    return getattr(loaded, "MANIFEST", MANIFEST)


class _ResourcesLoader:
    """Single cached catalog accessor shared by ``resource_mirrors`` and ``resource_releases``."""

    def __call__(self) -> dict[str, dict[str, Any]]:
        """Load local pins only; inspecting the catalog never reaches the network."""
        return _load_manifest(_active_manifest())

    def cache_clear(self) -> None:
        _load_manifest.cache_clear()

    def cache_info(self) -> Any:
        return _load_manifest.cache_info()


resources = _ResourcesLoader()

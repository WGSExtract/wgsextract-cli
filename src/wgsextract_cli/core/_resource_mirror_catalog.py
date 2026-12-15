"""Read-only loader for the local ``assets/resource_mirrors.json`` catalog."""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path
from typing import Any

MANIFEST = Path(__file__).parents[1] / "assets" / "resource_mirrors.json"


def load_resources(manifest: Path = MANIFEST) -> dict[str, dict[str, Any]]:
    """Load local pins from ``manifest``; never reaches the network."""
    data = json.loads(manifest.read_text(encoding="utf-8"))
    return {entry["upstream_url"]: entry for entry in data["resources"]}


@cache
def resources() -> dict[str, dict[str, Any]]:
    """Load local pins only; inspecting the catalog never reaches the network."""
    return load_resources(MANIFEST)

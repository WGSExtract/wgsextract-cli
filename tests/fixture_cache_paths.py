"""Run-scoped pytest cache paths, independent of tool and CLI test helpers."""

from __future__ import annotations

import os
from pathlib import Path

import pytest


def shared_basetemp_cache(
    tmp_path_factory: pytest.TempPathFactory, namespace: str
) -> Path:
    """A run-scoped cache dir shared across xdist workers in the same pytest run."""
    basetemp = tmp_path_factory.getbasetemp()
    root = basetemp.parent if os.environ.get("PYTEST_XDIST_WORKER") else basetemp
    return root / f".wgse-{namespace}-cache"

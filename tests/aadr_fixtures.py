"""AADR download fixture kept out of tests/conftest.py to narrow test fan-out."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import pytest


@pytest.fixture
def fake_aadr_download(monkeypatch: pytest.MonkeyPatch) -> bytes:
    """Serve a stand-in AADR 2M panel instead of fetching it; returns its bytes.
    Its GRCh37_to_GRCh38 chain ships with the bootstrap (#2609)."""
    from wgsextract_cli.core import aadr_resources

    data = b"rs1 1 0.001 100 A G\n"
    monkeypatch.setattr(
        aadr_resources, "AADR_2M_SHA256", hashlib.sha256(data).hexdigest()
    )

    def fetch(url: str, dest: str, **kwargs: Any) -> bool:
        Path(dest).write_bytes(data)
        return True

    monkeypatch.setattr(aadr_resources, "download_file", fetch)
    return data

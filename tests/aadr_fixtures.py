"""AADR download fixture kept out of tests/conftest.py to narrow test fan-out."""

from __future__ import annotations

import gzip
import hashlib
import io
import tarfile
from pathlib import Path
from typing import Any

import pytest


@pytest.fixture
def fake_aadr_download(monkeypatch: pytest.MonkeyPatch) -> bytes:
    """Serve a stand-in AADR v66.p1 bundle (HO, 1240K, 2M) instead of fetching it;
    returns the compressed 2M panel bytes."""
    from wgsextract_cli.core import aadr_resources

    ho_bytes = gzip.compress(b"# AADR\nrs1\t1\t0.01\t100\tA\tG\t1\n")
    two_m_bytes = gzip.compress(b"rs1 1 0.001 100 A G\n")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, payload in (
            (f"aadr/{aadr_resources.AADR_HO_1240K_FILENAME}", ho_bytes),
            (f"aadr/{aadr_resources.AADR_2M_GZ_FILENAME}", two_m_bytes),
            (f"aadr/{aadr_resources.AADR_README_FILENAME}", b"CC0\n"),
        ):
            info = tarfile.TarInfo(name=name)
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))
    archive_bytes = buf.getvalue()
    monkeypatch.setattr(
        aadr_resources,
        "AADR_ARCHIVE_SHA256",
        hashlib.sha256(archive_bytes).hexdigest(),
    )
    monkeypatch.setattr(
        aadr_resources,
        "AADR_HO_1240K_SHA256",
        hashlib.sha256(ho_bytes).hexdigest(),
    )
    monkeypatch.setattr(
        aadr_resources,
        "AADR_2M_GZ_SHA256",
        hashlib.sha256(two_m_bytes).hexdigest(),
    )

    def fetch(url: str, dest: str, **kwargs: Any) -> bool:
        Path(dest).write_bytes(archive_bytes)
        return True

    monkeypatch.setattr(aadr_resources, "download_file", fetch)
    return two_m_bytes

"""Stand-ins for the files ``data get bootstrap`` downloads after its archive.

Kept out of tests/conftest.py to narrow test fan-out.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import tarfile
from pathlib import Path
from typing import Any

import pytest


def _companion_files() -> dict[str, bytes]:
    """Small files, by URL, that pass the cytoband and gene-map installers."""
    from wgsextract_cli.core import ancestry_reference, cytobands, gene_map

    files = dict.fromkeys(
        (
            ancestry_reference.URL,
            ancestry_reference.REGIONS_URL,
            ancestry_reference.PAINTING_URL,
        ),
        b"ancestry reference",
    )
    chromosomes = [f"chr{name}" for name in (*range(1, 23), "X", "Y")]
    for build, (url, _digest) in cytobands.CYTOBAND_SOURCES.items():
        lengths = cytobands.CHROMOSOME_LENGTHS[build]
        table = "".join(
            f"{chrom}\t0\t{length}\tp11\tgneg\n"
            for chrom, length in zip(chromosomes, lengths, strict=True)
        )
        files[url] = gzip.compress(table.encode())
    ref_gene = ["0", "NM_1", "chr17", "+", "43044294", "43125364", *["0"] * 6]
    row = "\t".join([*ref_gene, "BRCA1", "cmpl", "cmpl", "0,\n"])
    for url in gene_map.GENE_MAP_URLS.values():
        files[url] = gzip.compress(row.encode())
    return files


@pytest.fixture
def fake_bootstrap_downloads(monkeypatch: pytest.MonkeyPatch) -> bytes:
    """Serve stand-in cytobands, gene maps, ancestry references and an AADR v66.p1
    bundle (HO, 1240K, 2M) instead of fetching them; returns the compressed 2M
    panel bytes."""
    from wgsextract_cli.core import (
        aadr_resources,
        ancestry_reference,
        cytobands,
        gene_map,
    )

    companions = _companion_files()

    def fetch_companion(url: str, dest: str, *args: Any, **kwargs: Any) -> bool:
        Path(dest).write_bytes(companions[url])
        return True

    for module in (ancestry_reference, cytobands, gene_map):
        monkeypatch.setattr(module, "download_file", fetch_companion)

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

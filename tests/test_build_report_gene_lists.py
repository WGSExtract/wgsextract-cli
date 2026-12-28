"""Regression tests for the report gene-list source downloader."""

from pathlib import Path

import pytest

from scripts import build_report_gene_lists


def test_fetch_bounds_a_stalled_source_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def stalled(url, timeout=None):
        assert timeout, "source read has no timeout"
        raise TimeoutError("stalled source")

    monkeypatch.setattr(build_report_gene_lists.urllib.request, "urlopen", stalled)
    with pytest.raises(TimeoutError, match="stalled source"):
        build_report_gene_lists._fetch(
            "https://example.org/genes.gff", tmp_path / "genes.gff"
        )

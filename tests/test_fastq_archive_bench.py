"""Disk estimates for synthetic archive benchmarking."""

import sys
from types import SimpleNamespace

from scripts import fastq_archive_bench as bench


def test_edge_fixture_fits_on_ten_gib(tmp_path, monkeypatch):
    monkeypatch.setattr(
        sys,
        "argv",
        ["bench", "--edge", "--csv", str(tmp_path / "bench.csv"), "--method", "bgzip"],
    )
    monkeypatch.setattr(
        bench.shutil, "disk_usage", lambda path: SimpleNamespace(free=10 << 30)
    )
    monkeypatch.setattr(
        bench, "_run", lambda *a: ["bgzip", 100, 1, 1, 1, 1, 1, 1, True]
    )
    assert bench.main() == 0
    assert (tmp_path / "bench.csv").is_file()

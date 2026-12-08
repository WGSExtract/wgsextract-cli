"""A consented analysis download never approves online-only inputs (#2202, #2375).

Public reference downloads and online-only file approvals are separate
consents: the reviewed ``/v1/downloads`` analysis launch carries no
online-only digest, so a run that would read an online-only input is refused
before any job starts or any file is fetched.
"""

from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path

import pytest

from tests.test_online_only_files import _CLOUD_REPARSE_TAG, _patch_cloud_stats
from wgsextract_cli.core.paths import FILE_ATTRIBUTE_OFFLINE
from wgsextract_cli.server import public_downloads
from wgsextract_cli.server.jobs import JobManager
from wgsextract_cli.server.operations import PathGuard, RequestError


def test_2202_analysis_download_launch_refuses_an_online_only_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "reference"
    library.mkdir()
    config = tmp_path / "config.toml"
    config.write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    calls = tmp_path / "sample.vcf"
    calls.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=248956422>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\n"
        "chr1\t2\t.\tA\tG\t.\tPASS\t.\tGT\t0/1\n",
        encoding="utf-8",
    )
    outdir = tmp_path / "out"
    outdir.mkdir()
    offline: dict[int, tuple[int, int]] = {}
    _patch_cloud_stats(monkeypatch, offline)
    guard = PathGuard([tmp_path])
    manager = JobManager(
        tmp_path / "state",
        config_path=config,
        allowed=[tmp_path],
        worker_command=[sys.executable, "-c", "raise SystemExit(1)"],
    )
    options = {"input": str(calls), "outdir": str(outdir)}
    try:
        status, plan = public_downloads.review_or_launch(
            manager,
            guard,
            {"kind": "analysis", "id": "ancestry/admixture", "options": options},
            None,
        )
        assert status == 200 and plan["kind"] == "public-download"

        offline[calls.stat().st_ino] = (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)
        job_id = str(uuid.uuid4())
        with pytest.raises(RequestError) as refused:
            public_downloads.review_or_launch(
                manager,
                guard,
                {
                    "kind": "analysis",
                    "id": "ancestry/admixture",
                    "options": options,
                    "plan": plan["plan"],
                    "network": "full",
                    "allow_large_download": True,
                },
                job_id,
            )
        assert (refused.value.status, refused.value.code) == (409, "file_online_only")
        assert manager.get(job_id) is None
        assert not manager.is_submitting(job_id)
        assert not any(library.rglob("*"))
    finally:
        manager.shutdown()

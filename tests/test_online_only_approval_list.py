"""An online-only approval covers only the list the person was shown (#2375)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlencode
from uuid import uuid4

import pytest

from tests.server_helpers import _serve
from tests.test_online_only_files import (
    _CLOUD_REPARSE_TAG,
    _forbid_reads,
    _patch_cloud_stats,
    _write_minimal_bam,
)
from wgsextract_cli.core.paths import FILE_ATTRIBUTE_OFFLINE
from wgsextract_cli.server.online_only_approval import online_only_digest

_WORKER = """
import json, sys
request = json.loads(sys.stdin.readline())
status = "failed" if request["op"] == "microarray" else "ok"
print(json.dumps({"event": "result", "result": {"status": status, "exit_code": 0}}), flush=True)
"""


class _Cloud:
    """Turns files online-only, as Windows cloud placeholders, mid-test."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.offline: dict[int, tuple[int, int]] = {}
        _patch_cloud_stats(monkeypatch, self.offline)

    def evict(self, *paths: Path) -> None:
        for path in paths:
            self.offline[path.stat().st_ino] = (
                FILE_ATTRIBUTE_OFFLINE,
                _CLOUD_REPARSE_TAG,
            )


def _sample(tmp_path: Path, name: str = "sample") -> tuple[Path, Path]:
    bam = _write_minimal_bam(tmp_path / f"{name}.bam")
    bai = tmp_path / f"{name}.bam.bai"
    bai.write_bytes(b"BAI\x01")
    return bam, bai


def _approve(digest: str | None) -> str:
    query = {"allow_online_only": "1"}
    if digest is not None:
        query["online_only_digest"] = digest
    return urlencode(query)


def _refused(status: int, body: dict[str, Any]) -> dict[str, Any]:
    assert (status, body["error"]["code"]) == (409, "file_online_only")
    disclosure: dict[str, Any] = body["online_only"]
    return disclosure


def test_2375_digest_names_the_list_not_its_order_or_spelling(tmp_path: Path) -> None:
    a, b = tmp_path / "a.bam", tmp_path / "b.bam"
    assert online_only_digest([a, b]) == online_only_digest([b, a, a])
    assert online_only_digest([a]) != online_only_digest([a, b])
    assert online_only_digest([a]) != online_only_digest([tmp_path / "x" / "a.bam"])


def test_2375_submission_refuses_a_list_that_changed_after_the_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud = _Cloud(monkeypatch)
    bam, bai = _sample(tmp_path)
    params = {"input": str(bam), "outdir": str(tmp_path / "out")}
    cloud.evict(bai)
    with _serve(
        tmp_path, [tmp_path], worker_command=[sys.executable, "-c", _WORKER]
    ) as client:
        shown = _refused(*client.request("POST", "/ops/info", params))
        assert shown["files"] == ["sample.bam.bai"]

        # The BAM goes online-only before the person approves the list above.
        cloud.evict(bam)
        attempts = _forbid_reads(monkeypatch, {bam, bai})
        status, body = client.request(
            "POST", f"/ops/info?{_approve(shown['digest'])}", params
        )
        current = _refused(status, body)
        assert sorted(current["files"]) == ["sample.bam", "sample.bam.bai"]
        assert current["digest"] != shown["digest"]
        assert "changed" in body["error"]["message"]
        # Allowing online-only files without a digest approves nothing.
        assert _refused(*client.request("POST", f"/ops/info?{_approve(None)}", params))
        assert client.request("GET", "/jobs")[1]["jobs"] == []
        assert attempts == []

        # The estimate names the same list; approving it admits the job.
        status, plan = client.request(
            "POST", "/estimate", {"op": "info", "params": params}
        )
        assert status == 200 and plan["online_only_digest"] == current["digest"]
        status, job = client.request(
            "POST", f"/ops/info?{_approve(current['digest'])}", params
        )
        assert status in (200, 202), job


def test_2375_rerun_and_alternate_output_check_the_approved_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud = _Cloud(monkeypatch)
    bam, bai = _sample(tmp_path)
    params = {"input": str(bam), "outdir": str(tmp_path / "out")}
    with _serve(
        tmp_path, [tmp_path], worker_command=[sys.executable, "-c", _WORKER]
    ) as client:

        def finished(path: str, body: object) -> str:
            status, job = client.request("POST", path, body)
            assert status in (200, 202), job
            status, done = client.request("GET", f"/jobs/{job['id']}?wait=10")
            assert status == 200 and done["status"] in {"succeeded", "failed"}
            return str(job["id"])

        info = finished("/ops/info", params)
        microarray = finished("/ops/microarray", params)
        cloud.evict(bam)
        rerun = f"/jobs/{info}/rerun?offline=1"
        shown = _refused(*client.request("POST", rerun))
        alternate = f"/jobs/{microarray}/alternate-output"
        new_outdir = {"outdir": str(tmp_path / "elsewhere")}
        status, plan = client.request("POST", f"{alternate}?check=1", new_outdir)
        assert status == 200 and plan["online_only_digest"] == shown["digest"]

        cloud.evict(bai)
        status, body = client.request("POST", f"{rerun}&{_approve(shown['digest'])}")
        current = _refused(status, body)
        assert "sample.bam.bai" in current["files"]
        status, body = client.request(
            "POST",
            f"{alternate}?{_approve(shown['digest'])}",
            new_outdir,
            headers={"X-WGSE-Job-ID": str(uuid4())},
        )
        assert _refused(status, body)["digest"] == current["digest"]
        assert len(client.request("GET", "/jobs")[1]["jobs"]) == 2

        status, job = client.request("POST", f"{rerun}&{_approve(current['digest'])}")
        assert status == 202 and job["rerun_of"] == info
        status, job = client.request(
            "POST",
            f"{alternate}?{_approve(current['digest'])}",
            new_outdir,
            headers={"X-WGSE-Job-ID": str(uuid4())},
        )
        assert status == 202 and job["rerun_of"] == microarray


def test_2375_batch_approval_covers_the_online_only_files_of_all_members(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud = _Cloud(monkeypatch)
    first, _ = _sample(tmp_path, "first")
    second, _ = _sample(tmp_path, "second")
    cloud.evict(first)
    request = {
        "op": "lineage/mt",
        "jobs": [
            {"id": str(uuid4()), "params": {"input": str(path)}}
            for path in (first, second)
        ],
    }
    with _serve(
        tmp_path, [tmp_path], worker_command=[sys.executable, "-c", _WORKER]
    ) as client:
        batch = "/jobs/analysis-batch"
        shown = _refused(*client.request("POST", batch, request))
        assert shown["files"] == ["first.bam"]

        cloud.evict(second)
        status, body = client.request(
            "POST", f"{batch}?{_approve(shown['digest'])}", request
        )
        current = _refused(status, body)
        assert sorted(current["files"]) == ["first.bam", "second.bam"]
        assert client.request("GET", "/jobs")[1]["jobs"] == []

        status, admitted = client.request(
            "POST", f"{batch}?{_approve(current['digest'])}", request
        )
        assert status == 202 and len(admitted["ids"]) == 2

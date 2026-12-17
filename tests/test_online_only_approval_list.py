"""An online-only approval covers only the list the person was shown (#2375),
including an unconfirmed reference (#2411)."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlencode
from uuid import uuid4

import pytest

from tests.htslib_helpers import needs_tools
from tests.online_only_helpers import (
    _CLOUD_REPARSE_TAG,
    _cloud_stat_key,
    _CloudStatKey,
    _forbid_reads,
    _patch_cloud_stats,
    _write_minimal_bam,
)
from tests.server_helpers import _serve, estimate_adapter
from tests.test_reference_probe_bounds import _admission_library
from wgsextract_cli.core import execution_context, online_only
from wgsextract_cli.core import paths as core_paths
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.paths import FILE_ATTRIBUTE_OFFLINE
from wgsextract_cli.core.ref_library.assets import MAX_INDEX_BYTES
from wgsextract_cli.server.job_paths import prepare_submission
from wgsextract_cli.server.online_only_approval import (
    OnlineOnlyRefused,
    online_only_digest,
    require_online_only_approval,
)
from wgsextract_cli.server.operation_specs import (
    find_spec as find,
)
from wgsextract_cli.server.operation_specs import (
    spec_operations as operations,
)
from wgsextract_cli.server.path_guard import PathGuard, RequestError

_WORKER = """
import json, sys
request = json.loads(sys.stdin.readline())
status = "failed" if request["op"] == "microarray/make" else "ok"
print(json.dumps({"event": "result", "result": {"status": status, "exit_code": 0}}), flush=True)
"""


class _Cloud:
    """Turns files online-only, as Windows cloud placeholders, mid-test."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.offline: dict[_CloudStatKey, tuple[int, int]] = {}
        _patch_cloud_stats(monkeypatch, self.offline)

    def evict(self, *paths: Path) -> None:
        for path in paths:
            self.offline[_cloud_stat_key(path.stat())] = (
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


def test_2375_digest_preserves_files_not_order_duplicates_or_home_expansion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = tmp_path / "a.bam", tmp_path / "b.bam"
    assert online_only_digest([a, b]) == online_only_digest([b, a, a])
    assert online_only_digest([a]) != online_only_digest([a, b])
    assert online_only_digest([a]) != online_only_digest([tmp_path / "x" / "a.bam"])
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    for spelling in (Path("a.bam"), Path("~/a.bam")):
        assert online_only_digest([spelling]) == online_only_digest([a])
    parent_path = tmp_path / "x" / ".." / "a.bam"
    with pytest.raises(RequestError, match="parent component"):
        online_only_digest([parent_path])
    with pytest.raises(RequestError, match="parent component"):
        online_only_digest([], [parent_path])


def test_2411_digest_encodes_every_name_distinctly_without_raising(
    tmp_path: Path,
) -> None:
    # Windows names and JSON can carry lone surrogates, which UTF-8 can't encode.
    assert online_only_digest([tmp_path / "\ud800.bam"]) != online_only_digest(
        [tmp_path / "\ud801.bam"]
    )
    assert online_only_digest([tmp_path / "\udcc3\udca9.bam"]) != online_only_digest(
        [tmp_path / "\u00e9.bam"]
    )


def test_2411_digest_binds_which_reference_is_unconfirmed(tmp_path: Path) -> None:
    first, second = tmp_path / "a" / "manifest.json", tmp_path / "b" / "manifest.json"
    assert online_only_digest([], [first]) != online_only_digest([], [second])
    assert online_only_digest([], [first]) != online_only_digest([], [])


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
        shown = _refused(*client.request("POST", "/ops/inspect", params))
        assert shown["files"] == ["sample.bam.bai"]

        # The BAM goes online-only before the person approves the list above.
        cloud.evict(bam)
        attempts = _forbid_reads(monkeypatch, {bam, bai})
        status, body = client.request(
            "POST", f"/ops/inspect?{_approve(shown['digest'])}", params
        )
        current = _refused(status, body)
        assert sorted(current["files"]) == ["sample.bam", "sample.bam.bai"]
        assert current["digest"] != shown["digest"]
        assert "changed" in body["error"]["message"]
        # Allowing online-only files without a digest approves nothing.
        assert _refused(
            *client.request("POST", f"/ops/inspect?{_approve(None)}", params)
        )
        assert client.request("GET", "/jobs")[1]["jobs"] == []
        assert attempts == []

        # The estimate names the same list; approving it admits the job.
        status, plan = client.request(
            "POST", "/estimate", {"op": "inspect", "params": params}
        )
        assert status == 200 and plan["online_only_digest"] == current["digest"]
        # A parent component is invalid even when it names the same file.
        (tmp_path / "x").mkdir()
        respelled = {**params, "input": str(tmp_path / "x" / ".." / "sample.bam")}
        status, body = client.request(
            "POST", f"/ops/inspect?{_approve(current['digest'])}", respelled
        )
        assert (status, body.get("error", {}).get("code")) == (400, "usage")
        assert body["error"]["message"] == "'input' must not contain a '..' component."
        status, job = client.request(
            "POST", f"/ops/inspect?{_approve(plan['online_only_digest'])}", params
        )
        assert status in (200, 202), job


def test_estimate_lists_both_online_only_paths_with_the_same_basename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bam = _write_minimal_bam(tmp_path / "sample.bam")
    directory = tmp_path / "subdir"
    directory.mkdir()
    other = _write_minimal_bam(directory / bam.name)
    inputs = sorted((str(bam), str(other)))
    _Cloud(monkeypatch).evict(bam, other)
    with _serve(tmp_path, [tmp_path], in_process=True) as client:
        params = {"inputs": inputs, "outdir": str(tmp_path / "out")}
        status, report = client.request(
            "POST", "/estimate", {"op": "ancestry/relate", "params": params}
        )
        assert status == 200, report
        rows = [
            row["path"]
            for row in report["diagnostics"]
            if row["code"] == "input_online_only"
        ]
        assert sorted(rows) == inputs
        shown = _refused(*client.request("POST", "/ops/ancestry/relate", params))
        assert (
            report["online_only_digest"]
            == shown["digest"]
            == online_only_digest([bam, other])
        )


@pytest.fixture
def online_only_symlink_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path]:
    refs = tmp_path / "refs"
    refs.mkdir()
    subdir = tmp_path / "cloud" / "subdir"
    subdir.mkdir(parents=True)
    link = refs / "link"
    try:
        link.symlink_to(subdir, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlinks are unavailable")
    approved, other = refs / "ref.fa", subdir.parent / "ref.fa"
    approved.write_text(">chr1\nA\n", encoding="utf-8")
    other.write_text(">chr1\nC\n", encoding="utf-8")
    through_link = link / ".." / other.name
    if os.name != "nt":
        assert through_link.samefile(other)
    _Cloud(monkeypatch).evict(approved, other)
    return approved, through_link


def test_2552_submission_rejects_approval_across_symlink_parent(
    tmp_path: Path, online_only_symlink_parent: tuple[Path, Path]
) -> None:
    approved, through_link = online_only_symlink_parent
    bam, _ = _sample(tmp_path)
    params = {
        "to": "cram",
        "input": str(bam),
        "outdir": str(tmp_path / "out"),
        "ref": str(approved),
    }
    with _serve(
        tmp_path, [tmp_path], worker_command=[sys.executable, "-c", _WORKER]
    ) as client:
        submit = "/ops/reads/convert"
        shown = _refused(*client.request("POST", submit, params))
        assert shown["files"] == ["ref.fa"]
        respelled = {**params, "ref": str(through_link)}
        status, body = client.request(
            "POST", f"{submit}?{_approve(shown['digest'])}", respelled
        )
        assert (status, body.get("error", {}).get("code")) == (400, "usage")
        assert body["error"]["message"] == "'ref' must not contain a '..' component."
        status, body = client.request(
            "POST", "/estimate", {"op": "reads/convert", "params": respelled}
        )
        assert (status, body.get("error", {}).get("code")) == (400, "usage")
        assert body["error"]["message"] == "'ref' must not contain a '..' component."
        assert client.request("GET", "/jobs")[1]["jobs"] == []


def test_2552_worker_approval_does_not_cross_symlink_parent(
    online_only_symlink_parent: tuple[Path, Path],
) -> None:
    approved, through_link = online_only_symlink_parent
    keys = require_online_only_approval(
        [approved], allow_online_only=True, digest=online_only_digest([approved])
    )
    with execution_context.bound(server_job=True, approved_online_only=keys):
        with online_only.reference_read(approved):
            pass
        with pytest.raises(OnlineOnlyError), online_only.reference_read(through_link):
            pytest.fail("Worker accepted another file under the approved reference key")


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

        info = finished("/ops/inspect", params)
        microarray = finished("/ops/microarray/make", params)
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


def _hide_reference(tmp_path: Path) -> None:
    """A manifest beside the input too large to read, which leaves the
    job's reference FASTA unconfirmed."""
    manifest = tmp_path / "manifest.json"
    manifest.write_text("{}", encoding="utf-8")
    os.truncate(manifest, MAX_INDEX_BYTES + 1)


@needs_tools("samtools")
def test_2411_an_unconfirmed_reference_needs_the_digest_that_disclosed_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bam, _ = _admission_library(
        tmp_path, monkeypatch, {"a.fa": "oversized", "b.fa": "online"}
    )
    params = {"to": "cram", "input": str(bam), "outdir": str(tmp_path / "out")}
    with _serve(
        tmp_path, [tmp_path], worker_command=[sys.executable, "-c", _WORKER]
    ) as client:
        submit = "/ops/reads/convert"
        shown = _refused(*client.request("POST", submit, params))
        assert shown["files"] == ["b.fa"]

        # The reference becomes unconfirmed before the person approves b.fa.
        _hide_reference(tmp_path)
        status, body = client.request(
            "POST", f"{submit}?{_approve(shown['digest'])}", params
        )
        assert (status, body["error"]["code"]) == (409, "reference_unconfirmed")
        assert "manifest.json" in body["error"]["message"]
        current = body["online_only"]
        assert current["files"] == [] and current["digest"] != shown["digest"]
        # Allowing online-only files without that digest approves nothing.
        status, body = client.request("POST", f"{submit}?{_approve(None)}", params)
        assert (status, body["online_only"]) == (409, current)
        assert client.request("GET", "/jobs")[1]["jobs"] == []

        status, plan = client.request(
            "POST", "/estimate", {"op": "reads/convert", "params": params}
        )
        assert status == 200 and plan["online_only_digest"] == current["digest"]
        status, job = client.request(
            "POST", f"{submit}?{_approve(current['digest'])}", params
        )
        assert status == 202, job

        batch = "/jobs/analysis-batch"
        request = {
            "op": "lineage/mt",
            "jobs": [{"id": str(uuid4()), "params": {"input": str(bam)}}],
        }
        status, body = client.request("POST", f"{batch}?{_approve(None)}", request)
        assert (status, body["error"]["code"]) == (409, "reference_unconfirmed")
        status, admitted = client.request(
            "POST", f"{batch}?{_approve(body['online_only']['digest'])}", request
        )
        assert status == 202 and len(admitted["ids"]) == 1


def test_2411_a_prepared_submission_runs_only_on_what_its_request_approved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud = _Cloud(monkeypatch)
    first, _ = _sample(tmp_path, "first")
    second, _ = _sample(tmp_path, "second")
    cloud.evict(first, second)
    manager = estimate_adapter(config_path=tmp_path / "config.toml")
    op = find("inspect")
    one, two = (
        manager.prepare_submission(
            op,
            {"input": str(path), "outdir": str(tmp_path / "out")},
            PathGuard([tmp_path]),
        )
        for path in (first, second)
    )
    approved = require_online_only_approval(
        one.online_only, allow_online_only=True, digest=one.online_only_digest
    )
    # Approving one job's files doesn't let another job read its own.
    with pytest.raises(OnlineOnlyRefused) as refused:
        two.require_approved(approved)
    assert refused.value.files == ["second.bam"]
    with pytest.raises(OnlineOnlyRefused):
        one.require_approved(frozenset())
    one.require_approved(approved)


@needs_tools("samtools")
def test_2411_a_reference_unconfirmed_after_the_files_were_approved_is_shown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bam, _ = _admission_library(
        tmp_path, monkeypatch, {"a.fa": "oversized", "b.fa": "local"}
    )
    bai = Path(f"{bam}.bai")
    bai.write_bytes(b"BAI\x01")
    evicted = (bai.stat().st_dev, bai.stat().st_ino)
    library_offline = core_paths.is_cloud_offline
    monkeypatch.setattr(
        core_paths,
        "is_cloud_offline",
        lambda info: library_offline(info) or (info.st_dev, info.st_ino) == evicted,
    )
    params = {"to": "cram", "input": str(bam), "outdir": str(tmp_path / "out")}
    with _serve(
        tmp_path, [tmp_path], worker_command=[sys.executable, "-c", _WORKER]
    ) as client:
        submit = "/ops/reads/convert"
        shown = _refused(*client.request("POST", submit, params))
        assert (shown["files"], shown["references"]) == (["sample.bam.bai"], [])

        # The reference becomes unconfirmed before the person approves the .bai.
        _hide_reference(tmp_path)
        status, body = client.request(
            "POST", f"{submit}?{_approve(shown['digest'])}", params
        )
        current = _refused(status, body)
        assert "manifest.json" in body["error"]["message"]
        assert current["files"] == shown["files"]
        assert current["references"] == ["manifest.json"]
        assert current["digest"] != shown["digest"]
        assert client.request("GET", "/jobs")[1]["jobs"] == []

        # The estimate names the references its digest binds.
        status, plan = client.request(
            "POST", "/estimate", {"op": "reads/convert", "params": params}
        )
        assert status == 200
        assert plan["online_only_digest"] == current["digest"]
        assert plan["online_only_references"] == current["references"]
        status, job = client.request(
            "POST", f"{submit}?{_approve(current['digest'])}", params
        )
        assert status == 202, job


@needs_tools("samtools")
def test_2411_every_unconfirmed_reference_of_a_job_is_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, _ = _admission_library(
        tmp_path, monkeypatch, {"a.fa": "oversized", "b.fa": "local"}
    )
    (tmp_path / "two").mkdir()
    second = Path(shutil.copy(first, tmp_path / "two" / "other.bam"))
    for folder in (tmp_path, tmp_path / "two"):
        _hide_reference(folder)
    submission = prepare_submission(
        operations()["ancestry/relate"],
        {"inputs": [str(first), str(second)], "outdir": str(tmp_path / "out")},
        PathGuard([tmp_path]),
        allowed=[str(tmp_path)],
        network=None,
        allow_large_download=False,
        rerun=False,
        default_outdir=None,
    )
    hidden = (tmp_path / "manifest.json", tmp_path / "two" / "manifest.json")
    assert submission.unconfirmed_references == hidden
    # Approving the first input's unconfirmed reference doesn't approve the second's.
    with pytest.raises(OnlineOnlyRefused) as refused:
        submission.require_admissible(
            allow_online_only=True,
            online_only_digest=online_only_digest([], hidden[:1]),
        )
    assert refused.value.to_dict()["online_only"]["references"] == [
        "manifest.json",
        "manifest.json",
    ]
    submission.require_admissible(
        allow_online_only=True, online_only_digest=submission.online_only_digest
    )


def test_2552_worker_online_only_key_keeps_parent_components(tmp_path: Path) -> None:
    direct = tmp_path / "track.tsv.gz"
    through_parent = tmp_path / "linked-folder" / ".." / direct.name
    assert execution_context.online_only_key(
        direct
    ) != execution_context.online_only_key(through_parent)

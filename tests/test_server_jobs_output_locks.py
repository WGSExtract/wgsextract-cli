"""Server job locks for writes outside the declared output directory."""

from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.server_data import fake_data as fake_data
from tests.server_data import slow_coverage as slow_coverage
from tests.server_fast_runtime import install_fast_server_workers
from tests.server_helpers import FAKE_DIR, _serve
from tests.server_helpers import work as work

pytestmark = pytest.mark.shared_fake_data


@pytest.fixture(autouse=True)
def _fast_runtime(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    install_fast_server_workers(monkeypatch)
    yield


@pytest.mark.parametrize(
    ("op", "into_work"),
    [
        (
            "reads/merge",
            lambda work, bam: {
                "inputs": [str(bam), str(bam)],
                "output": str(work / "m.bam"),
            },
        ),
        ("qc/multiqc", lambda work, bam: {"input": str(work)}),
    ],
    ids=["named-output", "folder-input"],
)
def test_a_job_writing_into_a_busy_folder_waits(
    tmp_path, work, fake_data, slow_coverage, op, into_work
):
    # PR #445 review: only the outdir was serialised, so a job that writes into
    # a busy folder by an output path or a folder input ran at the same time.
    bam, ref = fake_data
    other = tmp_path / "other"
    other.mkdir()
    with _serve(tmp_path, [work, other, FAKE_DIR], max_jobs=2) as client:
        busy = {"input": str(bam), "ref": str(ref), "outdir": str(work)}
        first = client.request("POST", "/ops/info/calculate-coverage", busy)[1]
        status, second = client.request(
            "POST", f"/ops/{op}", {**into_work(work, bam), "outdir": str(other)}
        )
        assert status == 202, second
        assert (first["status"], second["status"]) == ("running", "queued")
        _, listing = client.request("GET", "/jobs?detail=1&status=queued")
        (queued,) = listing["jobs"]
        assert queued["queue"] == {
            "position": 1,
            "reason": "output_folder",
            "blocking_job": first["id"],
        }


def test_2009_quick_coverage_queue_reports_the_running_blocker_and_position(
    tmp_path: Path, work: Path, fake_data: tuple[Path, Path], slow_coverage: Path
) -> None:
    bam, ref = fake_data
    with _serve(tmp_path, [work, FAKE_DIR]) as client:
        running = client.request(
            "POST",
            "/ops/info/calculate-coverage",
            {"input": str(bam), "ref": str(ref), "outdir": str(work / "running")},
        )[1]
        queued = []
        for folder in ("first", "second"):
            status, job = client.request(
                "POST",
                "/ops/info/coverage-sample",
                {"input": str(bam), "ref": str(ref), "outdir": str(work / folder)},
            )
            assert status == 202 and job["status"] == "queued", job
            queued.append(job["id"])

        headers = {"X-WGSE-Job-Inputs": "1"}
        _, listing = client.request(
            "GET", "/jobs?detail=1&status=queued", headers=headers
        )
        assert [row["id"] for row in listing["jobs"]] == queued
        for position, row in enumerate(listing["jobs"], start=1):
            assert row["queue"] == {
                "position": position,
                "reason": "analysis_slot",
                "blocking_job": running["id"],
            }
            assert row["inputs"]["paths"] == [str(bam)]

        assert client.request("DELETE", f"/jobs/{queued[0]}")[0] == 200
        _, remaining = client.request("GET", f"/jobs/{queued[1]}", headers=headers)
        assert remaining["queue"]["position"] == 1
        assert remaining["inputs"]["paths"] == [str(bam)]
        assert "inputs" not in client.request("GET", f"/jobs/{queued[1]}")[1]


def test_a_home_relative_folder_input_locks_the_folder_it_names(
    tmp_path, work, fake_data, slow_coverage, monkeypatch
):
    # PR #458 re-review: the lock read `~/reports` unexpanded, so it locked
    # the folder above, not the reports folder the job writes into.
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(work.parent))
    bam, ref = fake_data
    other = tmp_path / "other"
    other.mkdir()
    with _serve(tmp_path, [work, other, FAKE_DIR], max_jobs=2) as client:
        busy = {"input": str(bam), "ref": str(ref), "outdir": str(work)}
        first = client.request("POST", "/ops/info/calculate-coverage", busy)[1]
        status, second = client.request(
            "POST",
            "/ops/qc/multiqc",
            {"input": f"~/{work.name}", "outdir": str(other)},
        )
        assert status == 202, second
        assert (first["status"], second["status"]) == ("running", "queued")


@pytest.mark.parametrize(
    ("op", "into_work"),
    [
        (
            "analyze/comprehensive",
            lambda work, other: {
                "vcf_inputs": [str(work / "x.vcf")],
                "outdir": str(other),
            },
        ),
        (
            "analyze/batch-gen",
            lambda work, other: {
                "directory": str(other),
                "output": str(work / "b.csv"),
            },
        ),
    ],
    ids=["vcf-prepared-beside", "batch-file"],
)
def test_an_analyze_job_writing_into_a_busy_folder_waits(
    tmp_path, work, fake_data, slow_coverage, op, into_work
):
    # PR #463 review: comprehensive compresses and indexes a plain VCF beside
    # itself, and batch-gen writes its batch file, yet only outdir was locked.
    bam, ref = fake_data
    other = tmp_path / "other"
    other.mkdir()
    with _serve(tmp_path, [work, other, FAKE_DIR], max_jobs=2) as client:
        busy = {"input": str(bam), "ref": str(ref), "outdir": str(work)}
        first = client.request("POST", "/ops/info/calculate-coverage", busy)[1]
        status, second = client.request("POST", f"/ops/{op}", into_work(work, other))
        assert status == 202, second
        assert (first["status"], second["status"]) == ("running", "queued")


def test_a_repair_writing_its_output_into_a_busy_folder_waits(
    tmp_path, work, fake_data, slow_coverage
):
    # #478: a repair's --output may name a file outside its outdir.
    bam, ref = fake_data
    other = tmp_path / "other"
    other.mkdir()
    with _serve(tmp_path, [work, other, FAKE_DIR], max_jobs=2) as client:
        busy = {"input": str(bam), "ref": str(ref), "outdir": str(work)}
        first = client.request("POST", "/ops/info/calculate-coverage", busy)[1]
        status, second = client.request(
            "POST",
            "/ops/vcf/repair",
            {
                "source": "ftdna",
                "input": str(FAKE_DIR / "fake.vcf.gz"),
                "output": str(work / "r.vcf"),
                "outdir": str(other),
            },
        )
        assert status == 202, second
        assert (first["status"], second["status"]) == ("running", "queued")

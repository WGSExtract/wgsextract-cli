"""Server job locks for writes outside the declared output directory."""

import pytest

from tests.server_data import fake_data as fake_data
from tests.server_data import slow_coverage as slow_coverage
from tests.server_helpers import FAKE_DIR, _serve
from tests.server_helpers import work as work

pytestmark = pytest.mark.shared_fake_data


@pytest.mark.parametrize(
    ("op", "into_work"),
    [
        (
            "bam/merge",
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
            "/ops/repair/ftdna-vcf",
            {
                "input": str(FAKE_DIR / "fake.vcf.gz"),
                "output": str(work / "r.vcf"),
                "outdir": str(other),
            },
        )
        assert status == 202, second
        assert (first["status"], second["status"]) == ("running", "queued")

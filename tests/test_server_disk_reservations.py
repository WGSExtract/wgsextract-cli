"""Focused disk reservation and /v1/disks regressions."""

import shutil
from pathlib import Path

import pytest

from tests.server_helpers import Client, _serve
from tests.server_helpers import client as client
from tests.server_helpers import work as work
from wgsextract_cli.server.job_record import Job, save_record


@pytest.mark.parametrize(
    "separate_data_volume", [False, True], ids=["native", "separate-data-volume"]
)
def test_1997_disks_reports_allowed_filesystem_capacity(
    client: Client, work: Path, separate_data_volume: bool
) -> None:
    assert client.request("GET", "/disks", token=None)[0] == 401
    status, inventory = client.request("GET", "/disks")

    assert status == 200
    disks = inventory["disks"]
    if separate_data_volume:
        # Simulate the extra inventory row when fake data lives on a separate volume.
        disks.insert(
            0,
            {
                "name": str(work.with_name("fake_30x")),
                "total_bytes": 2048,
                "free_bytes": 1024,
                "reserved_bytes": 512,
            },
        )
    work_root = str(work.resolve())
    disk = next((entry for entry in disks if entry["name"] == work_root), None)
    assert disk is not None, inventory
    assert disk["total_bytes"] == shutil.disk_usage(work).total
    assert 0 < disk["free_bytes"] <= disk["total_bytes"]
    assert disk["reserved_bytes"] == 0


def test_1997_interrupted_job_recovery_does_not_restore_reservations(
    tmp_path: Path,
    work: Path,
) -> None:
    job = Job(
        "20261203-111200-112233",
        "reads/sort",
        "job",
        {"input": str(work / "sample.bam"), "outdir": str(work)},
        status="running",
    )
    jobs = tmp_path / "state" / "jobs"
    jobs.mkdir(parents=True)
    save_record(jobs, job.record())
    with _serve(tmp_path, [work]) as http:
        _, interrupted = http.request("GET", f"/jobs/{job.id}")
        assert interrupted["status"] == "interrupted"
        _, disk = http.request("GET", "/disks")
        assert disk["disks"][0]["reserved_bytes"] == 0


@pytest.mark.parametrize("op_name", ["reads/align", "reads/realign"])
def test_2181_alignment_fallback_reserves_reference_folder(
    op_name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.server import disk_reservations
    from wgsextract_cli.server.operation_specs import find_spec as find

    # No input file: the per-job estimator cannot inspect it, so the fallback runs.
    monkeypatch.setattr(disk_reservations, "configured_temp_directory", lambda: None)
    ref = tmp_path / "ref" / "hs38.fa"
    ref.parent.mkdir()
    out = tmp_path / "out"
    out.mkdir()
    with_ref = disk_reservations.estimate_job_disk(
        find(op_name), {"ref": str(ref)}, str(out), [str(out)]
    )
    without_ref = disk_reservations.estimate_job_disk(
        find(op_name), {}, str(out), [str(out)]
    )
    assert with_ref.unknown_device is False
    assert without_ref.unknown_device is True

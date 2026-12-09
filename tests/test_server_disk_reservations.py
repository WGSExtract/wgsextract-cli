"""Live filesystem budgets through the authenticated Disk API (#1997)."""

import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any

import psutil
import pytest

from tests.server_helpers import Client, _serve
from tests.server_helpers import work as work
from tests.test_server_library import client as client
from wgsextract_cli.core.config import settings
from wgsextract_cli.server.job_record import Job, save_record


def test_1997_disks_reports_allowed_filesystem_capacity(
    client: Client, work: Path
) -> None:
    assert client.request("GET", "/disks", token=None)[0] == 401

    status, inventory = client.request("GET", "/disks")

    assert status == 200
    [disk] = inventory["disks"]
    assert disk["name"] == str(work.resolve())
    assert disk["total_bytes"] == shutil.disk_usage(work).total
    assert 0 < disk["free_bytes"] <= disk["total_bytes"]
    assert disk["reserved_bytes"] == 0


_DISK_JOB = """
import json
import sys
import threading
import time
from pathlib import Path

request = json.loads(sys.stdin.readline())
print(json.dumps({"event": "progress", "stage": "waiting"}), flush=True)
if request["op"] == "reads/sort":
    # Like the real worker, stop when the server closes stdin to cancel.
    cancelled = threading.Event()
    threading.Thread(
        target=lambda: (sys.stdin.read(), cancelled.set()), daemon=True
    ).start()
    outdir = Path(request["params"]["outdir"])
    name = Path(request["params"]["input"]).name
    while not (outdir / f"finish-{name}").exists():
        if cancelled.is_set():
            sys.exit(130)
        time.sleep(0.01)
    print(json.dumps({"event": "result", "result": {"status": "ok"}}), flush=True)
else:
    sys.stdin.readline()
"""


def test_1997_disk_budgets_follow_active_jobs_and_distinct_filesystems(
    tmp_path: Path,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    temp = tmp_path / "scratch"
    temp.mkdir()
    alias = work / "nested"
    alias.mkdir()
    partial = temp / "sort.partial"
    partial.touch()
    input_ = work / "fixture.bam"
    input_.write_bytes(b"synthetic analysis input" * 100)
    monkeypatch.setitem(settings, "temp_directory", str(temp))
    real_stat = Path.stat
    usage = shutil.disk_usage(work)

    def stat_on_two_volumes(path: Path, **options: bool) -> os.stat_result:
        info = real_stat(path, **options)
        if path.is_relative_to(temp):
            fields = list(info)
            fields[2] += 1
            return os.stat_result(fields)
        return info

    def capacity(path: Path | str) -> object:
        available = (
            usage.free - real_stat(partial).st_size
            if Path(path).is_relative_to(temp)
            else usage.free
        )
        return usage._replace(free=available)

    monkeypatch.setattr(Path, "stat", stat_on_two_volumes)
    monkeypatch.setattr(shutil, "disk_usage", capacity)
    monkeypatch.setattr(psutil, "disk_partitions", lambda **_: [])

    with _serve(
        tmp_path,
        [work, alias, temp],
        worker_command=[sys.executable, "-c", _DISK_JOB],
    ) as client:

        def disks() -> dict[str, dict[str, Any]]:
            status, inventory = client.request("GET", "/disks")
            assert status == 200
            return {disk["name"]: disk for disk in inventory["disks"]}

        def wait_until_ready(job_id: str) -> None:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                _, job = client.request("GET", f"/jobs/{job_id}")
                if job.get("progress", {}).get("stage") == "waiting":
                    return
                assert job["status"] in {"queued", "running"}
                time.sleep(0.01)
            pytest.fail("The synthetic worker did not report progress.")

        assert set(disks()) == {str(work), str(temp)}
        first_status, first = client.request(
            "POST",
            "/ops/reads/sort",
            {"input": str(input_), "outdir": str(work), "threads": 2, "memory": "512M"},
        )
        later = work / "queued.bam"
        _, second = client.request(
            "POST",
            "/ops/reads/sort",
            {"input": str(later), "outdir": str(work), "threads": 2, "memory": "512M"},
        )
        queued_status, queued = client.request(
            "POST", "/ops/reads/index", {"input": str(input_)}
        )
        assert second["status"] == "queued"
        wait_until_ready(first["id"])
        assert (first_status, first["status"], queued_status, queued["status"]) == (
            202,
            "running",
            202,
            "queued",
        )
        before = disks()
        assert all(disk["reserved_bytes"] > 0 for disk in before.values())
        partial.write_bytes(b"x" * 4096)
        growing = disks()
        assert (
            growing[str(temp)]["free_bytes"] == before[str(temp)]["free_bytes"] - 4096
        )
        assert (
            growing[str(temp)]["reserved_bytes"] == before[str(temp)]["reserved_bytes"]
        )

        later.write_bytes(b"synthetic analysis input" * 200)
        (work / f"finish-{input_.name}").touch()
        _, finished = client.request("GET", f"/jobs/{first['id']}?wait=10")
        assert finished["status"] == "succeeded"
        wait_until_ready(second["id"])
        later_disks = disks()
        assert (
            later_disks[str(work)]["reserved_bytes"]
            > before[str(work)]["reserved_bytes"]
        )
        (work / f"finish-{later.name}").touch()
        _, completed = client.request("GET", f"/jobs/{second['id']}?wait=10")
        assert completed["status"] == "succeeded"
        wait_until_ready(queued["id"])
        unknown = disks()
        assert unknown[str(work)]["reserved_bytes"] is None
        assert unknown[str(work)]["unestimated_jobs"] == 1
        assert unknown[str(temp)]["reserved_bytes"] == 0
        assert client.request("DELETE", f"/jobs/{queued['id']}")[0] in {200, 202}
        _, cancelled = client.request("GET", f"/jobs/{queued['id']}?wait=10")
        assert cancelled["status"] == "cancelled"
        assert all(disk["reserved_bytes"] == 0 for disk in disks().values())
        automatic = work / "automatic.bam"
        automatic.write_bytes(input_.read_bytes())
        _, sorting = client.request(
            "POST", "/ops/reads/sort", {"input": str(automatic), "outdir": str(work)}
        )
        wait_until_ready(sorting["id"])
        assert all(disk["reserved_bytes"] is None for disk in disks().values())
        assert client.request("DELETE", f"/jobs/{sorting['id']}")[0] in {200, 202}


@pytest.mark.skipif(sys.platform != "linux", reason="Linux Btrfs mount inventory")
def test_1997_btrfs_subvolumes_share_one_capacity_entry(
    tmp_path: Path,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    subvolume = work / "subvolume"
    subvolume.mkdir()
    partitions = [
        SimpleNamespace(device="/dev/example", fstype="btrfs", mountpoint=str(path))
        for path in (work, subvolume)
    ]
    monkeypatch.setattr(psutil, "disk_partitions", lambda **_: partitions)
    real_stat = Path.stat

    def subvolume_device(path: Path, **options: bool) -> os.stat_result:
        info = real_stat(path, **options)
        if path == subvolume:
            fields = list(info)
            fields[2] += 1
            return os.stat_result(fields)
        return info

    monkeypatch.setattr(Path, "stat", subvolume_device)
    with _serve(tmp_path, [work, subvolume]) as client:
        status, response = client.request("GET", "/disks")
        assert status == 200
        assert [disk["name"] for disk in response["disks"]] == [str(work)]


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
    from wgsextract_cli.server.operations import find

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

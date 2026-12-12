"""Regressions for job-history removal coverage retention and durable sidecar cleanup (#2203)."""

from __future__ import annotations

import contextlib
import io
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from tests.server_helpers import Client, _serve
from tests.server_helpers import work as work
from wgsextract_cli.core.step_identity import file_fingerprint
from wgsextract_cli.server import job_logs
from wgsextract_cli.server.job_history import JobHistoryPolicy
from wgsextract_cli.server.job_record import Job, save_record
from wgsextract_cli.server.jobs import JobManager
from wgsextract_cli.server.library import file_stamp
from wgsextract_cli.server.library_lineage import LibraryIdentity
from wgsextract_cli.server.operations import PathGuard, RequestError, find
from wgsextract_cli.server.transport import Status


def _save_job(
    directory: Path,
    job_id: str,
    order: int,
    *,
    status: Status = "succeeded",
    op: str = "example-genome/list",
    params: dict[str, Any] | None = None,
    result: dict[str, Any] | None = None,
    rerun_of: str | None = None,
) -> None:
    timestamp = f"2026-01-01T00:00:{order:02}+00:00"
    save_record(
        directory,
        Job(
            id=job_id,
            op=op,
            kind="query",
            params=params or {},
            status=status,
            created=timestamp,
            finished=timestamp if status not in {"queued", "running"} else None,
            result=result,
            rerun_of=rerun_of,
        ).record(),
    )
    (directory / f"{job_id}.log").write_bytes(b"synthetic log\n")


def _coverage_result(
    bam: Path, *, depth: float, digest: str | None = None
) -> dict[str, Any]:
    identity = LibraryIdentity.from_stamp(bam.resolve(), file_stamp(bam.stat()))
    assert identity is not None
    return {
        "status": "ok",
        "inputs": [
            {
                "path": str(bam),
                "role": "input",
                "kind": "bam",
                "size_bytes": identity.size,
                "mtime": identity.mtime,
                "exists": True,
                "fingerprint": digest or file_fingerprint(bam),
            }
        ],
        "details": {"metrics": {"ard_mapped": depth}},
    }


def _library_file(client: Client, filename: str) -> dict[str, Any]:
    status, inventory = client.request("GET", "/library")
    assert status == 200, inventory
    return next(
        file
        for person in inventory["people"]
        for file in person["files"]
        if file["name"] == filename
    )


def test_2203_removing_newer_coverage_job_retains_older_library_coverage(
    tmp_path: Path, work: Path
) -> None:
    bam = work / "sample.bam"
    bam.write_bytes(b"synthetic bam content for coverage receipt")
    digest = file_fingerprint(bam)
    jobs_dir = tmp_path / "state" / "jobs"
    jobs_dir.mkdir(parents=True)

    _save_job(
        jobs_dir,
        "cov-older",
        1,
        op="info/calculate-coverage",
        params={"input": str(bam)},
        result=_coverage_result(bam, depth=14.2, digest=digest),
    )
    _save_job(
        jobs_dir,
        "cov-newer",
        2,
        op="info/coverage-sample",
        params={"input": str(bam)},
        result=_coverage_result(bam, depth=28.6, digest=digest),
    )
    _save_job(
        jobs_dir,
        "cov-newest",
        3,
        op="info/calculate-coverage",
        params={"input": str(bam)},
        result=_coverage_result(bam, depth=35.4, digest=digest),
    )

    with _serve(tmp_path, [work]) as client:
        entry = _library_file(client, bam.name)
        assert entry["coverage"]["job_id"] == "cov-newest"
        assert entry["coverage"]["mean_depth"] == pytest.approx(35.4)

        # Removing the newest job via HTTP must immediately fall back to cov-newer.
        status, removed = client.request("DELETE", "/job-history/cov-newest")
        assert (status, removed) == (200, {"removed": ["cov-newest"]})

        entry = _library_file(client, bam.name)
        assert entry["coverage"]["job_id"] == "cov-newer"
        assert entry["coverage"]["mean_depth"] == pytest.approx(28.6)

        # Removing cov-newer must immediately fall back to cov-older without restart.
        status, removed = client.request(
            "POST", "/job-history/remove", {"ids": ["cov-newer"]}
        )
        assert (status, removed) == (200, {"removed": ["cov-newer"]})

        entry = _library_file(client, bam.name)
        assert entry["coverage"]["job_id"] == "cov-older"
        assert entry["coverage"]["mean_depth"] == pytest.approx(14.2)

        # Removing the last survivor clears Library coverage.
        status, removed = client.request("DELETE", "/job-history/cov-older")
        assert (status, removed) == (200, {"removed": ["cov-older"]})
        assert "coverage" not in _library_file(client, bam.name)


def test_2203_single_job_retire_and_many_coverage_rows_preserve_survivors(
    tmp_path: Path, work: Path
) -> None:
    bam = work / "multi.bam"
    bam.write_bytes(b"synthetic bam content for single retire")
    stamp = file_stamp(bam.stat())
    identity = LibraryIdentity.from_stamp(bam.resolve(), stamp)
    assert identity is not None
    real_digest = file_fingerprint(bam)
    stale_digest = f"wgse-fp1:{'0' * 64}"

    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    # One older receipt for the real digest, plus 20 newer receipts for a different
    # digest sharing (path, size, mtime) to confirm per-digest ranking ignores duplicates.
    _save_job(
        jobs_dir,
        "cov-real-old",
        1,
        op="info/calculate-coverage",
        params={"input": str(bam)},
        result=_coverage_result(bam, depth=18.5, digest=real_digest),
    )
    _save_job(
        jobs_dir,
        "cov-real-new",
        2,
        op="info/calculate-coverage",
        params={"input": str(bam)},
        result=_coverage_result(bam, depth=31.0, digest=real_digest),
    )
    for idx in range(20):
        _save_job(
            jobs_dir,
            f"cov-other-{idx:02d}",
            10 + idx,
            op="info/calculate-coverage",
            params={"input": str(bam)},
            result=_coverage_result(bam, depth=99.0, digest=stale_digest),
        )

    manager = JobManager(jobs_dir, config_path=None, allowed=[work])
    try:
        before = manager.history.library_coverage([identity])
        assert before[identity]["job_id"] == "cov-real-new"
        assert before[identity].get("mean_depth") == pytest.approx(31.0)

        with (
            manager.history._lock,
            contextlib.closing(sqlite3.connect(manager.history.path)) as db,
        ):
            manager.history._retire(db, "cov-real-new")

        after = manager.history.library_coverage([identity])
        assert after[identity]["job_id"] == "cov-real-old"
        assert after[identity].get("mean_depth") == pytest.approx(18.5)
    finally:
        manager.shutdown()


def test_2203_remove_history_recovers_from_permission_error_on_sidecars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    locked_id = "6f1c5750-7b3c-4f2d-9c5d-22354a36d901"
    sibling_id = "8c5d99ab-09f8-4f6a-9870-9c2d1785e702"
    _save_job(jobs_dir, locked_id, 1, rerun_of="origin-a")
    _save_job(jobs_dir, sibling_id, 2, rerun_of="origin-b")

    lock_log = True
    real_unlink = Path.unlink

    def flaky_unlink(path: Path, *args: Any, **kwargs: Any) -> None:
        if lock_log and path == jobs_dir / f"{locked_id}.log":
            raise PermissionError(13, "The process cannot access the file", str(path))
        real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", flaky_unlink)
    manager = JobManager(jobs_dir, config_path=None)
    listing = find("example-genome/list")
    try:
        removed = manager.remove_history([locked_id, sibling_id])
        assert removed == [locked_id, sibling_id]
        assert manager.summaries() == []
        assert manager.get(locked_id) is None
        assert manager.get(sibling_id) is None

        # Sibling job and unlocked rerun sidecar were fully cleaned up.
        assert not (jobs_dir / f"{sibling_id}.json").exists()
        assert not (jobs_dir / f"{sibling_id}.json.retired").exists()
        assert not (jobs_dir / f"{sibling_id}.log").exists()
        assert not (jobs_dir / f"{sibling_id}.rerun").exists()
        assert not (jobs_dir / f"{locked_id}.json").exists()
        assert not (jobs_dir / f"{locked_id}.rerun").exists()

        # Locked log stays with its durable .json.retired tombstone and blocks ID reuse.
        assert (jobs_dir / f"{locked_id}.log").is_file()
        assert (jobs_dir / f"{locked_id}.json.retired").is_file()
        with pytest.raises(RequestError) as busy_id:
            manager.check_job_id(locked_id)
        assert (busy_id.value.status, busy_id.value.code) == (409, "job_id_in_use")
        with pytest.raises(RequestError) as submit_err:
            manager.submit(listing, {"target_root": str(tmp_path)}, job_id=locked_id)
        assert (submit_err.value.status, submit_err.value.code) == (
            409,
            "job_id_in_use",
        )

        # Once the reader releases the log, a subsequent removal call finishes cleanup
        # even when the job is no longer in history, and ID reuse succeeds cleanly.
        lock_log = False
        assert manager.remove_history([locked_id]) == []
        assert not (jobs_dir / f"{locked_id}.log").exists()
        assert not (jobs_dir / f"{locked_id}.json.retired").exists()
        manager.check_job_id(locked_id)
    finally:
        lock_log = False
        manager.shutdown()


def test_2203_pending_sidecar_cleanup_survives_restart_and_preserves_live_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    _save_job(jobs_dir, "locked-job", 1, rerun_of="origin")
    _save_job(jobs_dir, "live-job", 2, rerun_of="origin")

    lock_sidecars = True
    real_unlink = Path.unlink

    def flaky_unlink(path: Path, *args: Any, **kwargs: Any) -> None:
        if lock_sidecars and path in (
            jobs_dir / "locked-job.log",
            jobs_dir / "locked-job.rerun",
        ):
            raise PermissionError(13, "locked", str(path))
        real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", flaky_unlink)
    first = JobManager(jobs_dir, config_path=None)
    try:
        assert first.remove_history(["locked-job"], strict=True) == ["locked-job"]
        assert (jobs_dir / "locked-job.log").is_file()
        assert (jobs_dir / "locked-job.rerun").is_file()
        assert (jobs_dir / "locked-job.json.retired").is_file()
    finally:
        first.shutdown()

    # Stray tombstone alongside a live record must never touch the live job's sidecars.
    (jobs_dir / "live-job.json.retired").write_text("{}", encoding="utf-8")

    # Even if the lock persists through restart, it stays queued and drains on later save.
    second = JobManager(
        jobs_dir, config_path=None, history_policy=JobHistoryPolicy(10, 10**8)
    )
    try:
        assert not (jobs_dir / "live-job.json.retired").exists()
        assert (jobs_dir / "live-job.json").is_file()
        assert (jobs_dir / "live-job.log").is_file()
        assert (jobs_dir / "live-job.rerun").is_file()
        assert (jobs_dir / "locked-job.log").is_file()
        assert (jobs_dir / "locked-job.json.retired").is_file()

        lock_sidecars = False
        job = second.submit(find("example-genome/list"), {"target_root": str(tmp_path)})
        done = second.wait(job.id, 15)
        assert done is not None and done.status == "succeeded"
        with second._lock:
            assert second._lock.wait_for(
                lambda: job.id not in second._unsaved and job.id not in second._saving,
                timeout=5,
            )
        assert not (jobs_dir / "locked-job.log").exists()
        assert not (jobs_dir / "locked-job.rerun").exists()
        assert not (jobs_dir / "locked-job.json.retired").exists()
    finally:
        lock_sidecars = False
        second.shutdown()

    # Normal restart with no lock cleans up tombstoned sidecars immediately on startup.
    (jobs_dir / "crash-job.json.retired").write_text("{}", encoding="utf-8")
    (jobs_dir / "crash-job.log").write_bytes(b"orphaned log\n")
    (jobs_dir / "crash-job.rerun").write_text('{"id": "x"}', encoding="utf-8")
    third = JobManager(jobs_dir, config_path=None)
    try:
        assert not (jobs_dir / "crash-job.json.retired").exists()
        assert not (jobs_dir / "crash-job.log").exists()
        assert not (jobs_dir / "crash-job.rerun").exists()
    finally:
        third.shutdown()


def test_2203_log_reader_requests_windows_delete_sharing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log_file = tmp_path / "done.log"
    log_file.write_text("line 1\nline 2\n", encoding="utf-8")

    seen: list[dict[str, Any]] = []

    @contextlib.contextmanager
    def capture_open(value: str, guard: PathGuard, **kwargs: Any) -> Any:
        seen.append({"value": value, "guard": guard, **kwargs})
        with io.BytesIO(log_file.read_bytes()) as handle:
            yield handle

    monkeypatch.setattr(job_logs, "open_viewer_file", capture_open)
    with job_logs.read_job_log(log_file, tail=10) as (chunks, truncated):
        text = b"".join(chunks).decode("utf-8")
    assert text == "line 1\nline 2\n"
    assert truncated is False
    assert len(seen) == 1
    assert seen[0]["share_write"] is True
    assert seen[0]["share_delete"] is True


def test_2644_job_history_incremental_sync_and_rebuild_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    from wgsextract_cli.server import job_history as job_history_mod
    from wgsextract_cli.server.job_history import JobHistory

    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    allowed = [str(tmp_path)]
    policy = JobHistoryPolicy(min_jobs=10, max_bytes=10**8)

    def write_job(
        job_id: str,
        *,
        finished: str = "2026-01-01T00:00:01Z",
        rerun_of: str | None = None,
    ) -> None:
        record: dict[str, Any] = {
            "id": job_id,
            "op": "bam/info",
            "kind": "job",
            "status": "succeeded",
            "params": {},
            "created": "2026-01-01T00:00:00Z",
            "started": "2026-01-01T00:00:00Z",
            "finished": finished,
            "exit_code": 0,
            "result": {},
        }
        if rerun_of is not None:
            record["rerun_of"] = rerun_of
        job_history_mod.save_record(jobs_dir, record)

    write_job("job-a")
    write_job("job-b", rerun_of="job-a")
    write_job("job-c")

    reads: list[str] = []
    real_read = job_history_mod.read_record

    def counting_read(path: Path) -> Any:
        reads.append(path.stem)
        return real_read(path)

    monkeypatch.setattr(job_history_mod, "read_record", counting_read)

    # Initial cold build reads all 3 job records.
    first = JobHistory(jobs_dir, allowed, policy)
    assert set(reads) == {"job-a", "job-b", "job-c"}
    assert "job-a" in first._rerun_origins
    reads.clear()

    # Warm restart with unchanged files reads 0 records and preserves rerun_of pinning.
    warm = JobHistory(jobs_dir, allowed, policy)
    assert reads == []
    assert "job-a" in warm._rerun_origins
    assert {job["id"] for job in warm.summaries(None)} == {"job-a", "job-b", "job-c"}

    # Incremental diff: modify job-c, add job-d, remove job-b (which also re-checks job-a).
    write_job("job-c", finished="2026-01-02T00:00:05Z")
    write_job("job-d")
    (jobs_dir / "job-b.json").unlink()
    delta = JobHistory(jobs_dir, allowed, policy)
    assert set(reads) == {"job-a", "job-c", "job-d"}
    assert {job["id"] for job in delta.summaries(None)} == {"job-a", "job-c", "job-d"}
    assert delta._rerun_origins == set()
    reads.clear()

    # Schema version mismatch triggers automatic full rebuild.
    with sqlite3.connect(jobs_dir / "summaries.sqlite") as db:
        db.execute("PRAGMA user_version = 1")
    JobHistory(jobs_dir, allowed, policy)
    assert set(reads) == {"job-a", "job-c", "job-d"}
    reads.clear()

    # Corrupt SQLite file triggers automatic full rebuild.
    (jobs_dir / "summaries.sqlite").write_bytes(b"not a valid sqlite database")
    rebuilt = JobHistory(jobs_dir, allowed, policy)
    assert set(reads) == {"job-a", "job-c", "job-d"}
    assert {job["id"] for job in rebuilt.summaries(None)} == {"job-a", "job-c", "job-d"}
    reads.clear()

    # Changed allowed roots trigger automatic full rebuild.
    other = tmp_path / "other"
    other.mkdir()
    JobHistory(jobs_dir, [str(other)], policy)
    assert set(reads) == {"job-a", "job-c", "job-d"}

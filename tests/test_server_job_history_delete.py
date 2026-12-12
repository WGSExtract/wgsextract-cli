"""Regressions for job-history removal coverage retention and durable sidecar cleanup (#2203)."""

from __future__ import annotations

import contextlib
import io
import json
import os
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
    with contextlib.closing(sqlite3.connect(jobs_dir / "summaries.sqlite")) as db, db:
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


def test_2644_same_length_rerun_edit_and_corrupt_child_recompute_parent_pins(
    tmp_path: Path,
) -> None:
    from wgsextract_cli.server.job_history import JobHistory

    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    _save_job(jobs_dir, "parent-aaa", 1)
    _save_job(jobs_dir, "parent-bbb", 2)
    _save_job(jobs_dir, "child-0001", 3, rerun_of="parent-aaa")
    policy = JobHistoryPolicy(min_jobs=1, max_bytes=10**8)

    def keep_flags() -> dict[str, int]:
        with contextlib.closing(sqlite3.connect(jobs_dir / "summaries.sqlite")) as db:
            return dict(db.execute("SELECT id, keep_record FROM jobs").fetchall())

    first = JobHistory(jobs_dir, [str(tmp_path)], policy)
    assert first._rerun_origins == {"parent-aaa"}
    flags1 = keep_flags()
    assert flags1["parent-aaa"] == 1
    assert flags1["parent-bbb"] == 0

    # Replace child-0001.rerun with a same-length parent ID and preserve mtime.
    rerun_path = jobs_dir / "child-0001.rerun"
    orig_stat = rerun_path.stat()
    new_payload = rerun_path.read_text(encoding="utf-8").replace(
        "parent-aaa", "parent-bbb"
    )
    assert len(new_payload.encode("utf-8")) == orig_stat.st_size
    rerun_path.write_text(new_payload, encoding="utf-8")
    os.utime(rerun_path, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))

    reconciled = JobHistory(jobs_dir, [str(tmp_path)], policy)
    assert reconciled._rerun_origins == {"parent-bbb"}
    details = {item["id"]: item for item in reconciled.details(None)}
    assert details["child-0001"].get("rerun_of") == "parent-bbb"
    flags2 = keep_flags()
    assert flags2["parent-aaa"] == 0
    assert flags2["parent-bbb"] == 1

    # Corrupting child-0001.json must also release parent-bbb's stale pin.
    child_json = jobs_dir / "child-0001.json"
    child_stat = child_json.stat()
    child_json.write_bytes(b"X" * child_stat.st_size)
    os.utime(child_json, ns=(child_stat.st_atime_ns, child_stat.st_mtime_ns))

    after_corrupt = JobHistory(jobs_dir, [str(tmp_path)], policy)
    assert after_corrupt._rerun_origins == set()
    flags3 = keep_flags()
    assert "child-0001" not in flags3
    assert flags3["parent-bbb"] == 0


def test_2644_same_size_preserved_mtime_json_replacement_triggers_recovery(
    tmp_path: Path,
) -> None:
    from wgsextract_cli.server.job_history import JobHistory

    work = tmp_path / "work"
    work.mkdir()
    bam = work / "sample.bam"
    bam.write_bytes(b"B" * 64)
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()

    st = bam.stat()
    output_result = {
        "outputs": [
            {
                "path": str(bam),
                "canonical_path": str(bam.resolve()),
                "size_bytes": st.st_size,
                "mtime": "2026-01-01T00:00:00+00:00",
                "exists": True,
                "kind": "bam",
            }
        ],
        "inputs": [],
    }
    _save_job(jobs_dir, "job-recover", 1, op="reads/sort", result=output_result)
    _save_job(jobs_dir, "job-corrupt", 2, op="reads/sort", result=output_result)
    policy = JobHistoryPolicy(min_jobs=10, max_bytes=10**8)

    first = JobHistory(jobs_dir, [str(work)], policy)
    assert {j["id"]: j["status"] for j in first.summaries(None)} == {
        "job-recover": "succeeded",
        "job-corrupt": "succeeded",
    }
    with contextlib.closing(sqlite3.connect(jobs_dir / "summaries.sqlite")) as db:
        assert (
            db.execute(
                "SELECT COUNT(*) FROM library_outputs WHERE job_id = 'job-recover'"
            ).fetchone()[0]
            == 1
        )
        assert (
            db.execute(
                "SELECT COUNT(*) FROM library_outputs WHERE job_id = 'job-corrupt'"
            ).fetchone()[0]
            == 1
        )

    # Replace job-recover.json in place with an exact same-size nonterminal record & preserved mtime.
    recover_path = jobs_dir / "job-recover.json"
    recover_stat = recover_path.stat()
    orig_data = json.loads(recover_path.read_text(encoding="utf-8"))
    orig_data["status"] = "running"
    orig_data["finished"] = None
    orig_data["exit_code"] = None
    orig_data["result"] = None
    replacement = json.dumps(orig_data, separators=(",", ":")).encode("utf-8")
    assert len(replacement) <= recover_stat.st_size
    padded = replacement + b" " * (recover_stat.st_size - len(replacement))
    assert len(padded) == recover_stat.st_size
    recover_path.write_bytes(padded)
    os.utime(recover_path, ns=(recover_stat.st_atime_ns, recover_stat.st_mtime_ns))

    # Replace job-corrupt.json with exact same-size corrupt bytes & preserved mtime.
    corrupt_path = jobs_dir / "job-corrupt.json"
    corrupt_stat = corrupt_path.stat()
    corrupt_path.write_bytes(b"{" + b" " * (corrupt_stat.st_size - 1))
    os.utime(corrupt_path, ns=(corrupt_stat.st_atime_ns, corrupt_stat.st_mtime_ns))

    warm = JobHistory(jobs_dir, [str(work)], policy)
    statuses = {j["id"]: j["status"] for j in warm.summaries(None)}
    assert statuses == {"job-recover": "interrupted"}
    with contextlib.closing(sqlite3.connect(jobs_dir / "summaries.sqlite")) as db:
        assert db.execute("SELECT COUNT(*) FROM library_outputs").fetchone()[0] == 0


def test_2644_temporary_allowed_root_grant_is_rebuilt_on_restart(
    tmp_path: Path,
) -> None:
    from wgsextract_cli.server.job_history import JobHistory

    root_a = tmp_path / "root_a"
    root_b = tmp_path / "root_b"
    root_a.mkdir()
    root_b.mkdir()
    ext_out = root_b / "derived.vcf"
    ext_out.write_text("##fileformat=VCFv4.2\n#CHROM\tPOS\n", encoding="utf-8")
    st = ext_out.stat()
    identity = LibraryIdentity.from_stamp(ext_out.resolve(), file_stamp(st))
    assert identity is not None

    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    policy = JobHistoryPolicy(min_jobs=10, max_bytes=10**8)

    current_roots = [str(root_a)]
    history = JobHistory(jobs_dir, lambda: list(current_roots), policy)

    # Temporarily expand effective roots (e.g. a catalog grant) and save a finished job.
    current_roots.append(str(root_b))
    job = Job(
        id="temp-grant-job",
        op="vcf/sort",
        kind="job",
        params={},
        status="succeeded",
        created="2026-01-01T00:00:00+00:00",
        started="2026-01-01T00:00:00+00:00",
        finished="2026-01-01T00:00:05+00:00",
        exit_code=0,
        result={
            "outputs": [
                {
                    "path": str(ext_out),
                    "canonical_path": str(ext_out.resolve()),
                    "size_bytes": identity.size,
                    "mtime": identity.mtime,
                    "exists": True,
                    "kind": "vcf",
                }
            ],
            "inputs": [],
        },
    )
    assert history.save(job) is True
    with contextlib.closing(sqlite3.connect(jobs_dir / "summaries.sqlite")) as db:
        assert (
            db.execute(
                "SELECT COUNT(*) FROM library_outputs WHERE job_id = 'temp-grant-job'"
            ).fetchone()[0]
            == 1
        )

    # Revoke temporary grant and restart with the original roots.
    current_roots.remove(str(root_b))
    restarted = JobHistory(jobs_dir, lambda: list(current_roots), policy)
    assert restarted.library_results([identity]) == []
    with contextlib.closing(sqlite3.connect(jobs_dir / "summaries.sqlite")) as db:
        assert (
            db.execute(
                "SELECT COUNT(*) FROM library_outputs WHERE job_id = 'temp-grant-job'"
            ).fetchone()[0]
            == 0
        )


def test_2673_retargeting_allowed_symlink_between_restarts_triggers_reconciliation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.server import job_history as job_history_mod
    from wgsextract_cli.server.job_history import JobHistory

    root_a = tmp_path / "root_a"
    root_b = tmp_path / "root_b"
    root_a.mkdir()
    root_b.mkdir()
    allow_link = tmp_path / "allowed_link"
    try:
        allow_link.symlink_to(root_a, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable on this platform")

    out_a = root_a / "derived_a.vcf"
    out_a.write_text("##fileformat=VCFv4.2\n#CHROM\tPOS\n", encoding="utf-8")
    id_a = LibraryIdentity.from_stamp(out_a.resolve(), file_stamp(out_a.stat()))
    assert id_a is not None

    out_b = root_b / "derived_b.vcf"
    out_b.write_text("##fileformat=VCFv4.2\n#CHROM\tPOS\n", encoding="utf-8")
    id_b = LibraryIdentity.from_stamp(out_b.resolve(), file_stamp(out_b.stat()))
    assert id_b is not None

    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    policy = JobHistoryPolicy(min_jobs=10, max_bytes=10**8)

    _save_job(
        jobs_dir,
        "job-a",
        1,
        op="vcf/sort",
        result={
            "outputs": [
                {
                    "path": str(allow_link / "derived_a.vcf"),
                    "canonical_path": str(out_a.resolve()),
                    "size_bytes": id_a.size,
                    "mtime": id_a.mtime,
                    "exists": True,
                    "kind": "vcf",
                }
            ],
            "inputs": [],
        },
    )
    _save_job(
        jobs_dir,
        "job-b",
        2,
        op="vcf/sort",
        result={
            "outputs": [
                {
                    "path": str(allow_link / "derived_b.vcf"),
                    "canonical_path": str(out_b.resolve()),
                    "size_bytes": id_b.size,
                    "mtime": id_b.mtime,
                    "exists": True,
                    "kind": "vcf",
                }
            ],
            "inputs": [],
        },
    )

    first = JobHistory(jobs_dir, [str(allow_link)], policy)
    assert [res.job_id for res in first.library_results([id_a, id_b])] == ["job-a"]
    with contextlib.closing(sqlite3.connect(jobs_dir / "summaries.sqlite")) as db:
        fp_a = db.execute(
            "SELECT value FROM meta WHERE key = 'allowed_roots'"
        ).fetchone()[0]
        assert db.execute(
            "SELECT job_id FROM library_outputs ORDER BY job_id"
        ).fetchall() == [("job-a",)]

    # Retarget the --allow symlink from root_a to root_b before restarting.
    allow_link.unlink()
    allow_link.symlink_to(root_b, target_is_directory=True)

    reads: list[str] = []
    real_read = job_history_mod.read_record

    def counting_read(path: Path) -> Any:
        reads.append(path.stem)
        return real_read(path)

    monkeypatch.setattr(job_history_mod, "read_record", counting_read)

    restarted = JobHistory(jobs_dir, [str(allow_link)], policy)
    assert set(reads) == {"job-a", "job-b"}
    assert [res.job_id for res in restarted.library_results([id_a, id_b])] == ["job-b"]
    with contextlib.closing(sqlite3.connect(jobs_dir / "summaries.sqlite")) as db:
        fp_b = db.execute(
            "SELECT value FROM meta WHERE key = 'allowed_roots'"
        ).fetchone()[0]
        assert fp_b != fp_a
        assert db.execute(
            "SELECT job_id FROM library_outputs ORDER BY job_id"
        ).fetchall() == [("job-b",)]

"""Regressions for job-history removal coverage retention and durable sidecar cleanup (#2203)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from tests.server_helpers import Client, _serve
from tests.server_helpers import work as work
from wgsextract_cli.core.config import get_config_path
from wgsextract_cli.core.step_identity import file_fingerprint
from wgsextract_cli.server import job_history as job_history_module
from wgsextract_cli.server import job_logs
from wgsextract_cli.server.job_history import (
    JobHistory,
    JobHistoryPolicy,
    remove_job_history,
)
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


@pytest.mark.parametrize("winner", ["admit", "prune"])
def test_2294_prune_racing_rerun_admission_preserves_origin_or_rejects_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, winner: str
) -> None:
    """Pruning an older job and admitting a rerun of it serialize on the rerun
    lock: if admission wins after prune picked candidates, the origin record is
    pinned and kept; if prune retires the origin first, admission fails 404."""
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    _save_job(jobs_dir, "origin-job", 1, result=None)
    _save_job(jobs_dir, "newer-job", 2, result=None)
    history = JobHistory(jobs_dir, [], JobHistoryPolicy(min_jobs=1, max_bytes=0))

    child = Job(
        id="child-job",
        op="example-genome/list",
        kind="query",
        params={},
        status="queued",
        created="2026-01-01T00:00:03+00:00",
        rerun_of="origin-job",
    )

    if winner == "admit":
        prune_tid: list[int] = []
        stat_calls = 0
        candidate_selected = threading.Event()
        admitted = threading.Event()
        real_stat = Path.stat

        def pause_before_rerun_lock(
            self: Path, *, follow_symlinks: bool = True
        ) -> os.stat_result:
            nonlocal stat_calls
            info = real_stat(self, follow_symlinks=follow_symlinks)
            if (
                self == history.path
                and prune_tid
                and threading.get_ident() == prune_tid[0]
            ):
                stat_calls += 1
                # Second stat on summaries.sqlite occurs after candidate query
                # and immediately before acquiring the rerun lock.
                if stat_calls == 2:
                    candidate_selected.set()
                    assert admitted.wait(5)
            return info

        monkeypatch.setattr(Path, "stat", pause_before_rerun_lock)
        errors: list[BaseException] = []

        def run_prune() -> None:
            prune_tid.append(threading.get_ident())
            try:
                history.prune(lambda _job_id, _remove_record: True)
            except BaseException as error:  # noqa: BLE001 - asserted below
                errors.append(error)

        thread = threading.Thread(target=run_prune)
        try:
            thread.start()
            assert candidate_selected.wait(5)
            history.save_admitted(child)
            admitted.set()
            thread.join(5)
        finally:
            admitted.set()
            if thread.is_alive():
                thread.join(5)

        assert not errors
        assert (jobs_dir / "origin-job.json").is_file()
        assert not (jobs_dir / "origin-job.log").exists()
        assert (jobs_dir / "child-job.json").is_file()
        with contextlib.closing(sqlite3.connect(history.path)) as db:
            row = db.execute(
                "SELECT keep_record, log_bytes FROM jobs WHERE id = 'origin-job'"
            ).fetchone()
            assert row == (1, 0)
        return

    # winner == "prune": prune holds the rerun lock inside release() while
    # child admission reaches save_admitted() and blocks until origin is retired.
    in_release = threading.Event()
    child_entering = threading.Event()
    real_prepare = Job.prepare_reference_identity

    def notice_child_admit(self: Job, resolve: Any) -> None:
        real_prepare(self, resolve)
        if self.id == "child-job":
            child_entering.set()

    monkeypatch.setattr(Job, "prepare_reference_identity", notice_child_admit)

    def gated_release(job_id: str, remove_record: bool) -> bool:
        if job_id == "origin-job":
            assert remove_record is True
            in_release.set()
            assert child_entering.wait(5)
        return True

    admit_error: list[BaseException] = []

    def run_admit() -> None:
        try:
            history.save_admitted(child)
        except BaseException as error:  # noqa: BLE001 - asserted below
            admit_error.append(error)

    prune_errors: list[BaseException] = []

    def run_prune() -> None:
        try:
            history.prune(gated_release)
        except BaseException as error:  # noqa: BLE001 - asserted below
            prune_errors.append(error)

    prune_thread = threading.Thread(target=run_prune)
    admit_thread = threading.Thread(target=run_admit)
    try:
        prune_thread.start()
        assert in_release.wait(5)
        admit_thread.start()
        prune_thread.join(5)
        admit_thread.join(5)
    finally:
        child_entering.set()
        if prune_thread.is_alive():
            prune_thread.join(5)
        if admit_thread.is_alive():
            admit_thread.join(5)

    assert not prune_errors
    assert len(admit_error) == 1
    assert isinstance(admit_error[0], RequestError)
    assert (admit_error[0].status, admit_error[0].code) == (404, "unknown_job")
    assert not (jobs_dir / "origin-job.json").exists()
    assert not (jobs_dir / "child-job.json").exists()


def test_2294_concurrent_pending_save_and_library_reads_never_drop_result(
    tmp_path: Path, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Across the pending-to-SQLite handoff in JobHistory.save(), concurrent
    library_results, library_coverage, and guided_candidates never drop a
    newly finished job."""
    bam = work / "sample.bam"
    bam.write_bytes(b"synthetic bam content for handoff test")
    out_vcf = work / "derived.vcf"
    out_vcf.write_bytes(b"##fileformat=VCFv4.2\n")
    bam_id = LibraryIdentity.from_stamp(bam.resolve(), file_stamp(bam.stat()))
    vcf_id = LibraryIdentity.from_stamp(out_vcf.resolve(), file_stamp(out_vcf.stat()))
    assert bam_id is not None and vcf_id is not None

    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    history = JobHistory(
        jobs_dir, [str(work)], JobHistoryPolicy(min_jobs=10, max_bytes=10_000_000)
    )

    def make_finished_job(
        job_id: str, *, op: str, depth: float | None, order: int
    ) -> Job:
        ts = f"2026-01-01T00:00:{order:02}+00:00"
        result: dict[str, Any] = (
            _coverage_result(bam, depth=depth)
            if depth is not None
            else {"status": "ok", "inputs": []}
        )
        result["outputs"] = [
            {
                "path": str(out_vcf),
                "canonical_path": str(out_vcf.resolve()),
                "size_bytes": vcf_id.size,
                "mtime": vcf_id.mtime,
                "exists": True,
                "kind": "vcf",
            }
        ]
        return Job(
            id=job_id,
            op=op,
            kind="command",
            params={"input": str(bam)},
            status="succeeded",
            created=ts,
            finished=ts,
            result=result,
        )

    # Schedule A: reader snapshots pending and computes pending results before
    # acquiring self._lock; saver commits to SQLite and pops pending before
    # reader queries SQLite.
    job_a = make_finished_job(
        "job-handoff-a", op="info/calculate-coverage", depth=31.5, order=1
    )
    history.note_finished(job_a)

    reader_tid: list[int] = []
    reader_paused = threading.Event()
    save_finished = threading.Event()
    real_library_results = job_history_module.library_results

    def pause_reader_between_pending_and_sqlite(*args: Any, **kwargs: Any) -> Any:
        rows = real_library_results(*args, **kwargs)
        if reader_tid and threading.get_ident() == reader_tid[0]:
            reader_paused.set()
            assert save_finished.wait(5)
        return rows

    monkeypatch.setattr(
        job_history_module, "library_results", pause_reader_between_pending_and_sqlite
    )

    read_results: list[str] = []
    read_errors: list[BaseException] = []

    def run_reader() -> None:
        reader_tid.append(threading.get_ident())
        try:
            read_results.extend(
                item.job_id for item in history.library_results([vcf_id])
            )
        except BaseException as error:  # noqa: BLE001 - asserted below
            read_errors.append(error)

    reader = threading.Thread(target=run_reader)
    try:
        reader.start()
        assert reader_paused.wait(5)
        assert history.save(job_a) is True
        save_finished.set()
        reader.join(5)
    finally:
        save_finished.set()
        if reader.is_alive():
            reader.join(5)

    assert not read_errors
    assert "job-handoff-a" in read_results

    # Schedule B: saver pauses after save_record and before acquiring self._lock
    # for SQLite commit while coverage and guided readers inspect pending.
    monkeypatch.undo()
    job_b = make_finished_job(
        "job-handoff-b", op="info/calculate-coverage", depth=42.25, order=2
    )
    job_c = make_finished_job("job-handoff-c", op="lineage/y", depth=None, order=3)
    history.note_finished(job_b)
    history.note_finished(job_c)

    saver_tid: list[int] = []
    saver_paused = threading.Event()
    reads_done = threading.Event()
    real_save_record = job_history_module.save_record

    def pause_saver_after_json_write(*args: Any, **kwargs: Any) -> Any:
        written = real_save_record(*args, **kwargs)
        if saver_tid and threading.get_ident() == saver_tid[0]:
            saver_paused.set()
            assert reads_done.wait(5)
        return written

    monkeypatch.setattr(job_history_module, "save_record", pause_saver_after_json_write)
    saved_ok: list[bool] = []

    def run_saver() -> None:
        saver_tid.append(threading.get_ident())
        saved_ok.append(history.save(job_b))

    saver = threading.Thread(target=run_saver)
    try:
        saver.start()
        assert saver_paused.wait(5)
        cov_during = history.library_coverage([bam_id])
        assert cov_during[bam_id]["job_id"] == "job-handoff-b"
        assert cov_during[bam_id]["mean_depth"] == 42.25
        assert "job-handoff-c" in history.guided_candidates(str(bam.resolve()))
        reads_done.set()
        saver.join(5)
    finally:
        reads_done.set()
        if saver.is_alive():
            saver.join(5)

    assert saved_ok == [True]
    assert history.save(job_c) is True
    cov_after = history.library_coverage([bam_id])
    assert cov_after[bam_id]["job_id"] == "job-handoff-b"
    assert "job-handoff-c" in history.guided_candidates(str(bam.resolve()))


def test_2294_concurrent_remove_job_history_on_same_id_serializes_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two threads racing to remove the same finished job ID serialize via
    in-flight removal reservation: strictly one removes it and the other sees
    404 unknown_job with no file collision or leftover sidecars."""
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    _save_job(jobs_dir, "job-dup", 1, result=None)
    manager = JobManager(jobs_dir, config_path=get_config_path())
    try:
        barrier = threading.Barrier(2, timeout=5)
        barrier_done = threading.Event()
        first_at_replace = threading.Event()
        second_waiting = threading.Event()
        first_tid: list[int] = []
        caller_tids: set[int] = set()
        real_validate = job_history_module.validate_job_id
        real_replace = os.replace
        real_cond_wait = threading.Condition.wait

        def sync_validate(job_id: object) -> str:
            validated = real_validate(job_id)
            if validated == "job-dup":
                barrier.wait()
                barrier_done.set()
            return validated

        def hold_first_retire(src: Any, dst: Any) -> None:
            if (
                Path(src).name == "job-dup.json"
                and Path(dst).name == "job-dup.json.retired"
                and not first_at_replace.is_set()
            ):
                first_tid.append(threading.get_ident())
                first_at_replace.set()
                assert second_waiting.wait(5)
            real_replace(src, dst)

        def notice_second_wait(
            self: threading.Condition, timeout: float | None = None
        ) -> bool:
            tid = threading.get_ident()
            if (
                barrier_done.is_set()
                and tid in caller_tids
                and (not first_tid or tid != first_tid[0])
                and not second_waiting.is_set()
            ):
                second_waiting.set()
            return real_cond_wait(self, timeout)

        monkeypatch.setattr(job_history_module, "validate_job_id", sync_validate)
        monkeypatch.setattr(os, "replace", hold_first_retire)
        monkeypatch.setattr(threading.Condition, "wait", notice_second_wait)

        def call_remove() -> list[str] | BaseException:
            caller_tids.add(threading.get_ident())
            try:
                return remove_job_history(manager, ["job-dup"], strict=True)
            except BaseException as error:  # noqa: BLE001 - asserted below
                return error

        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                outcomes = [
                    fut.result(timeout=10)
                    for fut in (pool.submit(call_remove), pool.submit(call_remove))
                ]
        finally:
            second_waiting.set()

        removed = [item for item in outcomes if isinstance(item, list)]
        errors = [item for item in outcomes if isinstance(item, BaseException)]
        assert removed == [["job-dup"]]
        assert len(errors) == 1
        assert isinstance(errors[0], RequestError)
        assert (errors[0].status, errors[0].code) == (404, "unknown_job")
        assert second_waiting.is_set()
        assert not (jobs_dir / "job-dup.json").exists()
        assert not (jobs_dir / "job-dup.json.retired").exists()
        assert not (jobs_dir / "job-dup.log").exists()
    finally:
        manager.shutdown()

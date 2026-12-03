"""Server job history and event replay regressions."""

import json
import os
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from typing import Any

import pytest

from tests.server_helpers import _serve
from tests.server_helpers import work as work
from wgsextract_cli.core.file_lock import exclusive_lock
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.server import jobs
from wgsextract_cli.server.jobs import JobManager
from wgsextract_cli.server.operations import RequestError, find


def test_1209_event_replay_keeps_recent_events_and_final_status(tmp_path):
    manager = JobManager(
        tmp_path / "jobs",
        config_path=None,
        worker_command=[
            sys.executable,
            "-c",
            "import json, sys\n"
            "sys.stdin.readline()\n"
            "for step in range(1100):\n"
            "    print(json.dumps({'event': 'progress', 'message': str(step)}))\n"
            "print(json.dumps({'event': 'result', 'result': {'status': 'ok'}}))",
        ],
    )
    try:
        job = manager.submit(
            find("example-genome/list"), {"target_root": str(tmp_path)}
        )
        done = manager.wait(job.id, 10)
        assert done is not None and done.status == "succeeded"
        events, finished = manager.events(job.id, 0, 0)
        assert finished and events[-1]["status"] == "succeeded"
        assert events[0]["seq"] > 1
        assert events[-2]["message"] == "1099"
        resumed, _ = manager.events(job.id, events[-2]["seq"], 0)
        assert resumed == [events[-1]]
    finally:
        manager.shutdown()


def test_1209_evicting_finished_jobs_keeps_their_disk_records(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, "MAX_FINISHED_JOBS", 2)
    manager = JobManager(
        tmp_path / "jobs",
        config_path=None,
        worker_command=[str(tmp_path / "missing-worker")],
    )
    op = find("example-genome/list")
    params = {"target_root": str(tmp_path)}
    job_id = "86f82f25-86e5-423f-acec-1c996d97e259"
    try:
        first = manager.submit(op, params, job_id=job_id)
        assert manager.wait(first.id, 10).status == "failed"
        for _ in range(jobs.MAX_FINISHED_JOBS):
            latest = manager.submit(op, params)
            assert manager.wait(latest.id, 10).status == "failed"
        manager.shutdown()  # Flush the records and evict before querying them.
        old = manager.get(first.id)
        assert old is not None and old.status == "failed"
        events, done = manager.events(old.id, 42, 0)
        assert done and len(events) == 1
        assert (events[0]["seq"], events[0]["status"]) == (43, "failed")
        assert manager.events(latest.id, 0, 0)[0][-1]["status"] == "failed"
        assert first.id in {job["id"] for job in manager.summaries("failed")}
        assert manager.summaries("running") == []
        with pytest.raises(RequestError) as error:
            manager.submit(op, params, job_id=job_id)
        assert error.value.status == 409
    finally:
        manager.shutdown()
    restarted = JobManager(tmp_path / "jobs", config_path=None)
    try:
        history = restarted.summaries("failed")
        assert {first.id, latest.id} <= {job["id"] for job in history}
    finally:
        restarted.shutdown()


def test_1710_restarted_server_sse_reports_final_status(tmp_path, work):
    with _serve(tmp_path, [work]) as client:
        status, job = client.request(
            "POST", "/ops/example-genome/list?wait=10", {"target_root": str(work)}
        )
        assert (status, job["status"]) == (200, "succeeded")

    with _serve(tmp_path, [work]) as client:
        events = client.events(job["id"])
        assert [(event["type"], event["status"]) for event in events] == [
            ("status", "succeeded")
        ]


def test_2005_a_misnamed_job_record_does_not_authorize_the_wrong_job(tmp_path, work):
    with _serve(tmp_path, [work]) as client:
        status, job = client.request(
            "POST", "/ops/example-genome/list?wait=10", {"target_root": str(work)}
        )
        assert (status, job["status"]) == (200, "succeeded")

    record = tmp_path / "state" / "jobs" / f"{job['id']}.json"
    record.rename(record.with_name("different-job.json"))
    with _serve(tmp_path, [work]) as client:
        status, error = client.request("GET", "/jobs/different-job")
        assert status == 404
        assert error["error"]["code"] == "unknown_job"
        assert client.request("GET", "/jobs")[1]["jobs"] == []


@pytest.mark.parametrize("writer", [False, True], ids=["read", "write"])
def test_1710_stalled_sqlite_does_not_block_job_status(tmp_path, monkeypatch, writer):
    manager = JobManager(tmp_path / "jobs", config_path=None)
    entered, release = Event(), Event()
    connect = sqlite3.connect

    def blocked_connect(database, *args, **kwargs):
        if (kwargs.get("timeout") == 0) == writer:
            entered.set()
            assert release.wait(10)
        return connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", blocked_connect)
    with ThreadPoolExecutor(max_workers=2) as threads:
        try:
            job = manager.submit(
                find("example-genome/list"), {"target_root": str(tmp_path)}
            )
            if not writer:
                listing = threads.submit(manager.summaries)
            assert entered.wait(10)
            found = threads.submit(manager.get, job.id).result(timeout=3)
            assert found is not None and found.id == job.id
        finally:
            release.set()
            manager.shutdown()
        if not writer:
            assert [item["id"] for item in listing.result(timeout=3)] == [job.id]


@pytest.mark.parametrize("blocked_status", ["queued", "running", "succeeded"])
def test_1735_shutdown_bounds_blocked_record_publication(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    blocked_status: str,
) -> None:
    directory = tmp_path / "jobs"
    prior_id = "86f82f25-86e5-423f-acec-1c996d97e259"
    blocked_id = "a4a89cb1-6ba0-4bbb-8cb7-c3501c1aed56"
    prior_record = directory / f"{prior_id}.json"
    blocked_record = directory / f"{blocked_id}.json"
    prior_saved, entered, release, opened = Event(), Event(), Event(), Event()
    replace = os.replace
    read_text = Path.read_text

    def watch_read(path: Path, *args: Any, **kwargs: Any) -> str:
        if path == blocked_record and entered.is_set() and not release.is_set():
            opened.set()
        return read_text(path, *args, **kwargs)

    def blocked_replace(source: Path, dest: Path, *args: Any, **kwargs: Any) -> None:
        if dest == blocked_record:
            if (
                json.loads(Path(source).read_text(encoding="utf-8"))["status"]
                == blocked_status
            ):
                # Expose the queued file before submission returns to exercise
                # polling against Windows' no-replace-while-open rule.
                if blocked_status == "queued":
                    replace(source, dest, *args, **kwargs)
                entered.set()
                assert release.wait(15)
                if blocked_status == "queued":
                    return
        replace(source, dest, *args, **kwargs)
        if (
            dest == prior_record
            and json.loads(prior_record.read_text(encoding="utf-8"))["status"]
            == "succeeded"
        ):
            prior_saved.set()

    monkeypatch.setattr(os, "replace", blocked_replace)
    monkeypatch.setattr(Path, "read_text", watch_read)
    monkeypatch.setattr(jobs, "CANCEL_GRACE_SECONDS", 0.1)
    monkeypatch.setattr(jobs, "SHUTDOWN_FLUSH_SECONDS", 0.1)
    manager = JobManager(
        directory,
        config_path=None,
        worker_command=[
            sys.executable,
            "-c",
            "import json, pathlib, sys\n"
            "request = sys.stdin.readline()\n"
            "if request:\n"
            "    folder = pathlib.Path(json.loads(request)['params']['outdir'])\n"
            "    (folder / 'ran').touch()\n"
            "    if folder.name == 'hold':\n"
            '        print(\'{"event":"progress","stage":"ready"}\', flush=True)\n'
            "        sys.stdin.readline()\n"
            "    else:\n"
            "        print(json.dumps({'event': 'result', 'result': {'status': 'ok'}}))",
        ],
    )
    op = find("qc/fake-data")
    first, blocked = tmp_path / "first", tmp_path / "blocked"
    first.mkdir()
    blocked.mkdir()
    with ThreadPoolExecutor(max_workers=2) as threads:
        try:
            manager.submit(op, {"outdir": str(first)}, job_id=prior_id)
            assert prior_saved.wait(10)
            durable = prior_record.read_bytes()
            holder = None
            if blocked_status == "queued":
                hold = tmp_path / "hold"
                hold.mkdir()
                holder = manager.submit(op, {"outdir": str(hold)})
                events, _ = manager.events(holder.id, 2, 10)
                assert events and events[0]["stage"] == "ready"
            submission = threads.submit(
                manager.submit, op, {"outdir": str(blocked)}, job_id=blocked_id
            )
            assert entered.wait(10)
            threads.submit(manager.shutdown).result(timeout=3)
            assert "shutdown timed out" in caplog.text
            assert prior_record.read_bytes() == durable
            if holder is not None:
                assert threads.submit(manager.get, blocked_id).result(timeout=3) is None
                if sys.platform == "win32":
                    assert manager.get(blocked_id.upper()) is None
                assert not opened.is_set()
                # Cancellation must reach a running worker even while another
                # request is blocked publishing its initial queued record.
                stopped = threads.submit(manager.wait, holder.id, 3).result(timeout=4)
                assert stopped is not None and stopped.status == "interrupted"
            with pytest.raises(WGSExtractError, match="Another wgsextract server"):
                JobManager(directory, config_path=None)
        finally:
            release.set()
            manager.shutdown()
        assert submission.result(timeout=3).id == blocked_id

    # Wait for the old owner before rebuilding the index from the records.
    with exclusive_lock(directory / "owner", timeout=10):
        pass
    restarted = JobManager(directory, config_path=None)
    try:
        assert prior_record.read_bytes() == durable
        expected = {
            prior_id: "succeeded",
            blocked_id: "succeeded" if blocked_status == "succeeded" else "interrupted",
        }
        if holder is not None:
            expected[holder.id] = "interrupted"
        assert {job["id"]: job["status"] for job in restarted.summaries()} == expected
        assert (blocked / "ran").exists() == (blocked_status == "succeeded")
    finally:
        restarted.shutdown()

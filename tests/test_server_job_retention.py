"""Server job history and event replay regressions."""

import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from tests.server_helpers import _serve
from tests.server_helpers import work as work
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

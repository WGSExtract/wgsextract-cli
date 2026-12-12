"""Server job history and event replay regressions."""

import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from threading import Event
from time import monotonic
from types import SimpleNamespace
from typing import Any

import pytest

from tests.server_fast_runtime import hold_worker_command, install_fast_server_workers
from tests.server_helpers import TOKEN, Client, _serve
from tests.server_helpers import work as work
from wgsextract_cli.core.config import save_config, scoped_config, typed_settings
from wgsextract_cli.core.file_lock import exclusive_lock
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.core.workspace_activity import desktop_data_dir
from wgsextract_cli.server import job_history, jobs
from wgsextract_cli.server.http_api import Server
from wgsextract_cli.server.job_history import JobHistoryPolicy
from wgsextract_cli.server.job_record import FINISHED, Job, read_record, save_record
from wgsextract_cli.server.jobs import JobManager
from wgsextract_cli.server.operations import PathGuard, RequestError, find
from wgsextract_cli.server.transport import Status


@pytest.fixture(autouse=True)
def _fast_runtime(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    install_fast_server_workers(monkeypatch)
    yield


def _saved_job(
    directory: Path,
    job_id: str,
    order: int,
    *,
    status: Status = "failed",
    result: dict[str, Any] | None = None,
    op: str = "example-genome/list",
    params: dict[str, Any] | None = None,
    card: bool | None = None,
    year: int = 2026,
) -> None:
    timestamp = f"{year}-01-01T00:00:{order:02}+00:00"
    save_record(
        directory,
        Job(
            id=job_id,
            op=op,
            kind="query",
            params=params or {},
            card=card,
            status=status,
            created=timestamp,
            finished=timestamp if status not in {"queued", "running"} else None,
            result=result,
        ).record(),
    )
    (directory / f"{job_id}.log").write_bytes(b"synthetic log\n" * 8000)


def test_2101_minimum_and_saved_result_survive_zero_byte_budget(tmp_path: Path) -> None:
    directory = tmp_path / "jobs"
    directory.mkdir()
    output = tmp_path / "synthetic-output.txt"
    output.write_text("test data", encoding="utf-8")
    saved_result = {
        "status": "ok",
        "outputs": [{"path": str(output)}],
        "details": {"verification": {"status": "equivalent", "removable": True}},
    }
    _saved_job(directory, "linked", 0, status="succeeded", result=saved_result)
    _saved_job(directory, "unlinked", 1)
    (directory / "unlinked.log").write_bytes(b"")
    _saved_job(directory, "latest", 2)
    _saved_job(directory, "resumable", 3, status="running")
    manager = JobManager(
        directory, config_path=None, history_policy=JobHistoryPolicy(1, 0)
    )
    try:
        assert {item["id"]: item["status"] for item in manager.summaries()} == {
            "linked": "succeeded",
            "latest": "failed",
            "resumable": "interrupted",
        }
        linked = manager.get("linked")
        assert linked is not None and linked.view(full=True)["result"] == saved_result
        assert output.read_text(encoding="utf-8") == "test data"
        assert not manager.log_path("linked").exists()
        assert not manager.log_path("unlinked").exists()
        assert manager.get("unlinked") is None
        assert manager.log_path("latest").is_file()
        assert manager.log_path("resumable").is_file()
        usage = manager.history_usage()
        assert usage["jobs"] == 3 and usage["bytes"] > usage["max_bytes"]
    finally:
        manager.shutdown()


def test_2101_real_worker_status_results_are_prunable_but_linked_reruns_survive(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "jobs"
    manager = JobManager(directory, config_path=None, card=True)
    listing = find("example-genome/list")
    params = {"target_root": str(tmp_path)}
    try:
        old = [
            manager.submit(listing, params, card=True),
            manager.submit(listing, params),
            manager.submit(
                find("info"),
                {"input": str(tmp_path / "missing.bam"), "outdir": str(tmp_path)},
                card=False,
            ),
        ]
        for job, status in zip(old, ("succeeded", "succeeded", "failed"), strict=True):
            done = manager.wait(job.id, 15)
            assert done is not None and done.status == status
            assert "result" in done.view()
        origin = manager.submit(listing, params)
        retry = manager.submit(listing, params, rerun_of=origin.id)
        for job in (origin, retry):
            done = manager.wait(job.id, 15)
            assert done is not None and done.status == "succeeded"
    finally:
        manager.shutdown()

    restarted = JobManager(
        directory, config_path=None, history_policy=JobHistoryPolicy(0, 0)
    )
    try:
        assert {item["id"] for item in restarted.summaries()} == {origin.id, retry.id}
        assert all(restarted.get(job.id) is None for job in old)
    finally:
        restarted.shutdown()


def test_2101_download_resume_card_and_verification_survive_pruning(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "jobs"
    directory.mkdir()
    _saved_job(directory, "download-crashed", 0, op="example-genome/download")
    _saved_job(directory, "download-cancelled", 1, op="ref/library", status="cancelled")
    _saved_job(directory, "not-resumable", 2, op="ref/library", params={"force": True})
    _saved_job(
        directory,
        "requested-card",
        3,
        status="succeeded",
        result={"status": "ok", "outputs": []},
        card=True,
    )
    _saved_job(
        directory,
        "verification",
        4,
        op="bam/verify-conversion",
        status="succeeded",
        result={"status": "ok", "details": {"verification": {"removable": True}}},
    )
    card = tmp_path / "saved-card.html"
    card.write_text("<p>Synthetic result</p>", encoding="utf-8")
    _saved_job(
        directory,
        "saved-card",
        5,
        result={
            "status": "failed",
            "outputs": [{"role": "result_card", "path": str(card)}],
        },
    )
    manager = JobManager(
        directory, config_path=None, history_policy=JobHistoryPolicy(0, 0)
    )
    try:
        assert {item["id"] for item in manager.summaries()} == {
            "download-crashed",
            "download-cancelled",
            "saved-card",
            "verification",
        }
        assert card.read_text(encoding="utf-8") == "<p>Synthetic result</p>"
        assert not list(directory.glob("*.log"))
    finally:
        manager.shutdown()


def test_2103_pruning_retries_after_workspace_cleanup_without_another_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    activity = desktop_data_dir() / "workspace-activity"
    activity.mkdir(parents=True)
    directory = tmp_path / "jobs"
    directory.mkdir()
    # This candidate sorts after the live job. Its removal proves the sweep
    # reached and deferred the blocked job before we release workspace cleanup.
    _saved_job(directory, "younger", 0, year=2099)
    baseline = JobManager(directory, config_path=None)
    budget = baseline.history_usage()["bytes"] + 16 * 1024
    baseline.shutdown()
    job_id = "86f82f25-86e5-423f-acec-1c996d97e259"
    cleanup, release, swept, retried = (Event() for _ in range(4))
    unlink = Path.unlink

    def watch_unlink(path: Path, *args: Any, **kwargs: Any) -> None:
        if path.parent == activity and path.name.startswith("use-"):
            cleanup.set()
            assert release.wait(15)
        unlink(path, *args, **kwargs)
        if path == directory / "younger.log":
            swept.set()
        elif path == directory / f"{job_id}.log":
            retried.set()

    monkeypatch.setattr(Path, "unlink", watch_unlink)
    manager = JobManager(
        directory,
        config_path=None,
        history_policy=JobHistoryPolicy(0, budget),
        worker_command=[
            sys.executable,
            "-c",
            "import sys; sys.stdin.readline(); print('synthetic log\\n' * 20000)",
        ],
    )
    try:
        manager.submit(
            find("example-genome/list"), {"target_root": str(tmp_path)}, job_id=job_id
        )
        assert cleanup.wait(10)
        assert swept.wait(10)
        assert manager.history_usage()["bytes"] > budget
        assert manager.get(job_id) is not None
        release.set()
        assert retried.wait(10)
        assert manager.history_usage()["jobs"] == 0
        assert manager.get(job_id) is None
    finally:
        release.set()
        manager.shutdown()


def test_2103_failed_batch_keeps_published_output_links_but_not_scratch_outputs(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "jobs"
    directory.mkdir()
    published = tmp_path / "annotated.txt"
    published.write_text("completed batch member", encoding="utf-8")
    expected = {"path": str(published), "role": "vep_annotated", "exists": True}
    _saved_job(
        directory,
        "failed-batch",
        0,
        op="annotate/vep",
        result={"status": "failed", "outputs": [expected]},
    )
    _saved_job(
        directory,
        "no-published-outputs",
        1,
        op="annotate/vep",
        result={
            "status": "failed",
            "outputs": [
                {"path": str(tmp_path / "missing.txt"), "exists": False},
                {
                    "path": str(tmp_path / "scratch.txt"),
                    "exists": True,
                    "artifact": {"retained": False},
                },
            ],
        },
    )
    manager = JobManager(
        directory, config_path=None, history_policy=JobHistoryPolicy(0, 0)
    )
    try:
        batch = manager.get("failed-batch")
        assert batch is not None and batch.status == "failed"
        assert batch.view()["result"]["outputs"] == [expected]
        assert published.read_text(encoding="utf-8") == "completed batch member"
        assert manager.get("no-published-outputs") is None
    finally:
        manager.shutdown()


def test_2101_job_completion_prunes_oldest_only_until_under_budget(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "jobs"
    directory.mkdir()
    _saved_job(directory, "oldest", 0)
    _saved_job(directory, "second", 1)
    initial = JobManager(directory, config_path=None)
    budget = initial.history_usage()["bytes"] + 16 * 1024
    initial.shutdown()
    manager = JobManager(
        directory,
        config_path=None,
        history_policy=JobHistoryPolicy(0, budget),
        worker_command=[
            sys.executable,
            "-c",
            "import sys; sys.stdin.readline(); print('synthetic log\\n' * 8000)",
        ],
    )
    try:
        assert [item["id"] for item in manager.summaries()] == ["oldest", "second"]
        newest = manager.submit(
            find("example-genome/list"), {"target_root": str(tmp_path)}
        )
        finished = manager.wait(newest.id, 10)
        assert finished is not None and finished.status == "failed"
    finally:
        manager.shutdown()
    assert [item["id"] for item in manager.summaries()] == ["second", newest.id]
    assert manager.get("oldest") is None
    assert manager.history_usage()["bytes"] <= budget


def test_2101_restart_recovers_crash_between_retiring_record_and_removing_summary(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "state" / "jobs"
    directory.mkdir(parents=True)
    _saved_job(directory, "retire", 0)
    _saved_job(directory, "keep", 1)
    crashed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os, sys\n"
            "from pathlib import Path\n"
            "from wgsextract_cli.server.job_history import JobHistoryPolicy\n"
            "from wgsextract_cli.server.jobs import JobManager\n"
            "replace = os.replace\n"
            "def crash_after_retire(src, dst):\n"
            "    replace(src, dst)\n"
            "    if Path(dst).suffix == '.retired':\n"
            "        os._exit(93)\n"
            "os.replace = crash_after_retire\n"
            "JobManager(Path(sys.argv[1]), config_path=None,"
            " history_policy=JobHistoryPolicy(1, 0))\n",
            str(directory),
        ],
        timeout=20,
        check=False,
    )
    assert crashed.returncode == 93
    with _serve(tmp_path, [tmp_path]) as client:
        status, _ = client.request("GET", "/job-history", token=None)
        assert status == 401
        status, history = client.request("GET", "/job-history")
        assert status == 200 and history["jobs"] == 1
        assert history["bytes"] > (directory / "keep.log").stat().st_size
        status, listing = client.request("GET", "/jobs")
        assert status == 200 and [item["id"] for item in listing["jobs"]] == ["keep"]
        assert client.request("GET", "/jobs/retire")[0] == 404
        assert client.request("GET", "/jobs/keep/log")[0] == 200
    assert not list(directory.glob("*.retired"))


def test_2101_config_accepts_integer_history_policy_and_rejects_negative_limit(
    tmp_path: Path,
) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        "server_job_history_min_jobs = 25\nserver_job_history_max_bytes = 8388608\n",
        encoding="utf-8",
    )
    with scoped_config(config):
        assert typed_settings().server_job_history_min_jobs == 25
        assert typed_settings().server_job_history_max_bytes == 8388608
        with pytest.raises(WGSExtractError, match="server_job_history_max_bytes"):
            save_config({"server_job_history_max_bytes": -1})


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


def test_2203_remove_single_history_entry_preserves_outputs_and_persists_across_restart(
    tmp_path: Path, work: Path
) -> None:
    jobs_dir = tmp_path / "state" / "jobs"
    jobs_dir.mkdir(parents=True)
    output_file = work / "result.vcf.gz"
    card_file = work / "result.card.html"
    output_file.write_text("saved variant output", encoding="utf-8")
    card_file.write_text("<html>saved card</html>", encoding="utf-8")
    result = {
        "status": "ok",
        "outputs": [
            {"path": str(output_file), "role": "vcf", "exists": True},
            {"path": str(card_file), "role": "result_card", "exists": True},
        ],
    }
    _saved_job(jobs_dir, "keep-me", 0, status="succeeded", result=result)
    _saved_job(jobs_dir, "remove-me", 1, status="succeeded", result=result)
    (jobs_dir / "remove-me.rerun").write_text('{"id": "keep-me"}', encoding="utf-8")

    with _serve(tmp_path, [work]) as client:
        # DELETE /v1/jobs/{id} still cancels active jobs and refuses finished ones.
        status, err = client.request("DELETE", "/jobs/remove-me")
        assert (status, err["error"]["code"]) == (409, "finished")

        # Missing auth or query params are rejected.
        assert client.request("DELETE", "/job-history/remove-me", token=None)[0] == 401
        status, err = client.request("DELETE", "/job-history/remove-me?force=1")
        assert (status, err["error"]["code"]) == (400, "usage")

        # Removing a single finished entry removes its record, log and rerun sidecar.
        status, body = client.request("DELETE", "/job-history/remove-me")
        assert (status, body) == (200, {"removed": ["remove-me"]})
        assert client.request("GET", "/jobs/remove-me")[0] == 404
        assert client.request("DELETE", "/job-history/remove-me")[0] == 404
        status, listing = client.request("GET", "/jobs")
        assert status == 200 and [job["id"] for job in listing["jobs"]] == ["keep-me"]
        status, usage = client.request("GET", "/job-history")
        assert status == 200 and usage["jobs"] == 1

    assert not (jobs_dir / "remove-me.json").exists()
    assert not (jobs_dir / "remove-me.log").exists()
    assert not (jobs_dir / "remove-me.rerun").exists()
    assert output_file.read_text(encoding="utf-8") == "saved variant output"
    assert card_file.read_text(encoding="utf-8") == "<html>saved card</html>"

    # Removal persists across server restart.
    with _serve(tmp_path, [work]) as client:
        status, listing = client.request("GET", "/jobs")
        assert status == 200 and [job["id"] for job in listing["jobs"]] == ["keep-me"]
        assert client.request("GET", "/jobs/remove-me")[0] == 404


def test_2203_remove_history_refuses_active_jobs_and_clears_only_finished(
    tmp_path: Path, work: Path
) -> None:
    output_file = work / "done-output.txt"
    output_file.write_text("keep on disk", encoding="utf-8")
    jobs_dir = tmp_path / "state" / "jobs"
    jobs_dir.mkdir(parents=True)
    _saved_job(
        jobs_dir,
        "done-ok",
        0,
        status="succeeded",
        result={"status": "ok", "outputs": [{"path": str(output_file)}]},
    )
    _saved_job(jobs_dir, "done-fail", 1, status="failed")
    _saved_job(jobs_dir, "done-cancel", 2, status="cancelled")
    _saved_job(jobs_dir, "done-interrupted", 3, status="interrupted")

    hold_worker = hold_worker_command()
    out_running = work / "run1"
    out_queued = work / "run2"
    out_running.mkdir()
    out_queued.mkdir()

    with _serve(tmp_path, [work], max_jobs=1, worker_command=hold_worker) as client:
        status, running = client.request(
            "POST", "/ops/qc/fake-data", {"outdir": str(out_running)}
        )
        assert status == 202 and running["status"] == "running"
        status, queued = client.request(
            "POST", "/ops/qc/fake-data", {"outdir": str(out_queued)}
        )
        assert status == 202 and queued["status"] == "queued"

        # Single removal refuses running and queued jobs (including case variants).
        for active_id in (running["id"], running["id"].upper(), queued["id"]):
            status, err = client.request("DELETE", f"/job-history/{active_id}")
            assert (status, err["error"]["code"]) == (409, "job_active")

        # Bulk removal with an active ID refuses the entire batch atomically.
        status, err = client.request(
            "POST",
            "/job-history/remove",
            {"ids": ["done-ok", running["id"]]},
        )
        assert (status, err["error"]["code"]) == (409, "job_active")
        assert client.request("GET", "/jobs/done-ok")[0] == 200

        # all_finished removes every finished job while leaving active jobs intact.
        status, cleared = client.request(
            "POST", "/job-history/remove", {"all_finished": True}
        )
        assert status == 200
        assert set(cleared["removed"]) == {
            "done-ok",
            "done-fail",
            "done-cancel",
            "done-interrupted",
        }
        status, listing = client.request("GET", "/jobs")
        assert {job["id"]: job["status"] for job in listing["jobs"]} == {
            running["id"]: "running",
            queued["id"]: "queued",
        }
        assert output_file.read_text(encoding="utf-8") == "keep on disk"

        # Active jobs can still be cancelled normally via DELETE /v1/jobs/{id}.
        assert client.request("DELETE", f"/jobs/{queued['id']}")[0] == 200
        assert client.request("DELETE", f"/jobs/{running['id']}")[0] in (200, 202)
        stopped = client.request("GET", f"/jobs/{running['id']}?wait=10")[1]
        assert stopped["status"] == "cancelled"

    assert output_file.read_text(encoding="utf-8") == "keep on disk"
    with _serve(tmp_path, [work]) as client:
        status, listing = client.request("GET", "/jobs")
        assert {job["id"] for job in listing["jobs"]} == {running["id"], queued["id"]}


def test_2203_remove_history_bulk_ids_validates_and_preserves_unselected_and_outputs(
    tmp_path: Path, work: Path
) -> None:
    output_a = work / "sample-a.bam"
    output_b = work / "sample-b.bam"
    output_a.write_text("bam-a", encoding="utf-8")
    output_b.write_text("bam-b", encoding="utf-8")
    jobs_dir = tmp_path / "state" / "jobs"
    jobs_dir.mkdir(parents=True)
    _saved_job(
        jobs_dir,
        "job-a",
        0,
        status="succeeded",
        result={"status": "ok", "outputs": [{"path": str(output_a)}]},
    )
    _saved_job(
        jobs_dir,
        "job-b",
        1,
        status="failed",
        result={"status": "failed", "outputs": [{"path": str(output_b)}]},
    )
    _saved_job(jobs_dir, "job-c", 2, status="cancelled")

    with _serve(tmp_path, [work]) as client:
        for bad_body in (
            {},
            {"ids": []},
            {"ids": ["job-a"], "all_finished": True},
            {"all_finished": False},
            {"ids": ["../escape"]},
            {"ids": "job-a"},
            {"unexpected": True},
        ):
            status, _ = client.request("POST", "/job-history/remove", bad_body)
            assert status == 400, bad_body

        status, body = client.request(
            "POST",
            "/job-history/remove",
            {"ids": ["job-a", "job-b", "already-gone", "job-a"]},
        )
        assert (status, body) == (200, {"removed": ["job-a", "job-b"]})
        status, listing = client.request("GET", "/jobs")
        assert [job["id"] for job in listing["jobs"]] == ["job-c"]

    assert output_a.read_text(encoding="utf-8") == "bam-a"
    assert output_b.read_text(encoding="utf-8") == "bam-b"

    with _serve(tmp_path, [work]) as client:
        status, listing = client.request("GET", "/jobs")
        assert [job["id"] for job in listing["jobs"]] == ["job-c"]


def test_2203_remove_history_refuses_non_loopback_listener(
    tmp_path: Path, work: Path
) -> None:
    jobs_dir = tmp_path / "state" / "jobs"
    jobs_dir.mkdir(parents=True)
    _saved_job(jobs_dir, "saved-1", 0, status="succeeded")
    manager = JobManager(jobs_dir, config_path=None, allowed=[work])
    server = Server(
        0,
        TOKEN,
        manager,
        PathGuard([work]),
        listen="0.0.0.0",
        allowed_hosts=frozenset({"genomes.example"}),
        public_url="https://genomes.example",
    )
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    try:
        client = Client(f"http://127.0.0.1:{server.server_address[1]}")
        headers = {"Host": "genomes.example"}
        status, err = client.request("DELETE", "/job-history/saved-1", headers=headers)
        assert (status, err["error"]["code"]) == (403, "job_history_local_only")
        status, err = client.request(
            "POST", "/job-history/remove", {"ids": ["saved-1"]}, headers=headers
        )
        assert (status, err["error"]["code"]) == (403, "job_history_local_only")
        assert (jobs_dir / "saved-1.json").is_file()
    finally:
        with contextlib.suppress(Exception):
            server.shutdown()
            server.server_close()
        manager.shutdown()
        thread.join(timeout=5)


def test_2203_submission_rejects_job_id_while_removal_is_in_flight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    job_id = "2b5f7a4d-9a8d-4f90-8c34-3f62f2c3a411"
    _saved_job(jobs_dir, job_id, 0, status="succeeded")
    (jobs_dir / f"{job_id}.rerun").write_text('{"id": "origin"}', encoding="utf-8")

    unlinking_log, release_unlink = Event(), Event()
    real_unlink = Path.unlink

    def paused_unlink(path: Path, *args: Any, **kwargs: Any) -> None:
        if path == jobs_dir / f"{job_id}.log":
            unlinking_log.set()
            assert release_unlink.wait(10)
        real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", paused_unlink)
    manager = JobManager(jobs_dir, config_path=None)
    listing = find("example-genome/list")
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            removal = pool.submit(manager.remove_history, [job_id], strict=True)
            assert unlinking_log.wait(10)
            assert not (jobs_dir / f"{job_id}.json").exists()

            with pytest.raises(RequestError) as check_err:
                manager.check_job_id(job_id)
            assert (check_err.value.status, check_err.value.code) == (
                409,
                "job_id_in_use",
            )

            with pytest.raises(RequestError) as submit_err:
                manager.submit(listing, {"target_root": str(tmp_path)}, job_id=job_id)
            assert (submit_err.value.status, submit_err.value.code) == (
                409,
                "job_id_in_use",
            )

            release_unlink.set()
            assert removal.result(timeout=5) == [job_id]
            assert not (jobs_dir / f"{job_id}.log").exists()
            assert not (jobs_dir / f"{job_id}.rerun").exists()

            reused = manager.submit(
                listing, {"target_root": str(tmp_path)}, job_id=job_id
            )
            done = manager.wait(reused.id, 15)
            assert done is not None and done.status == "succeeded"
            assert (jobs_dir / f"{job_id}.json").is_file()
            assert (jobs_dir / f"{job_id}.log").is_file()
        finally:
            release_unlink.set()
            manager.shutdown()


def test_2203_remove_history_rejects_blank_and_raw_query_strings(
    tmp_path: Path, work: Path
) -> None:
    jobs_dir = tmp_path / "state" / "jobs"
    jobs_dir.mkdir(parents=True)
    _saved_job(jobs_dir, "remove-me", 0, status="succeeded")

    with _serve(tmp_path, [work]) as client:
        for query in ("?force=1", "?force", "?force=", "?&", "?="):
            status, err = client.request("DELETE", f"/job-history/remove-me{query}")
            assert (status, err["error"]["code"]) == (400, "usage"), query
            status, err = client.request(
                "POST", f"/job-history/remove{query}", {"ids": ["remove-me"]}
            )
            assert (status, err["error"]["code"]) == (400, "usage"), query
        assert client.request("GET", "/jobs/remove-me")[0] == 200
    assert (jobs_dir / "remove-me.json").is_file()


def test_2203_bulk_history_removal_uses_indexed_batch_queries(
    tmp_path: Path, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def run_bulk(label: str, count: int) -> tuple[list[str], list[str]]:
        jobs_dir = tmp_path / label / "jobs"
        jobs_dir.mkdir(parents=True)
        ids: list[str] = []
        for idx in range(count):
            job_id = f"cov-{idx:03d}"
            ids.append(job_id)
            bam = work / f"{label}-{idx:03d}.bam"
            _saved_job(
                jobs_dir,
                job_id,
                idx % 60,
                status="succeeded",
                op="info/calculate-coverage",
                params={"input": str(bam)},
                result={
                    "status": "ok",
                    "inputs": [
                        {
                            "path": str(bam),
                            "role": "input",
                            "kind": "bam",
                            "size_bytes": 100,
                            "mtime": "2026-01-01T00:00:00+00:00",
                            "exists": True,
                            "fingerprint": f"wgse-fp1:{idx:064x}",
                        }
                    ],
                    "details": {"metrics": {"ard_mapped": 30.5}},
                },
            )
        manager = JobManager(jobs_dir, config_path=None, allowed=[work])
        try:
            with contextlib.closing(sqlite3.connect(manager.history.path)) as db:
                assert (
                    db.execute("SELECT COUNT(*) FROM coverage_sources").fetchone()[0]
                    == count
                )
                for table, column in (
                    ("jobs", "id"),
                    ("library_outputs", "job_id"),
                    ("guided_sources", "job_id"),
                    ("coverage_sources", "job_id"),
                ):
                    plan = [
                        row[3]
                        for row in db.execute(
                            f"EXPLAIN QUERY PLAN DELETE FROM {table} "
                            f"WHERE {column} IN (SELECT value FROM json_each(?))",
                            (json.dumps(ids),),
                        ).fetchall()
                    ]
                    assert any(f"SEARCH {table} USING" in step for step in plan), plan
                    assert not any(f"SCAN {table}" in step for step in plan), plan

            executed: list[str] = []
            real_connect = sqlite3.connect

            class _CountingConnection(sqlite3.Connection):
                def execute(
                    self, sql: str, *args: Any, **kwargs: Any
                ) -> sqlite3.Cursor:
                    executed.append(sql)
                    return super().execute(sql, *args, **kwargs)

            def counting_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
                kwargs.setdefault("factory", _CountingConnection)
                conn: sqlite3.Connection = real_connect(*args, **kwargs)
                return conn

            monkeypatch.setattr(sqlite3, "connect", counting_connect)
            removed = manager.remove_history(ids)
            monkeypatch.setattr(sqlite3, "connect", real_connect)
            assert removed == ids
            assert manager.history_usage()["jobs"] == 0
            with contextlib.closing(sqlite3.connect(manager.history.path)) as db:
                assert db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
                assert (
                    db.execute("SELECT COUNT(*) FROM coverage_sources").fetchone()[0]
                    == 0
                )
        finally:
            manager.shutdown()
        deletes = [stmt for stmt in executed if stmt.startswith("DELETE ")]
        return executed, deletes

    small_all, small_deletes = run_bulk("small", 5)
    large_all, large_deletes = run_bulk("large", 60)
    assert len(small_deletes) == 4
    assert len(large_deletes) == 4
    assert len(large_all) == len(small_all) == 5


def test_2203_remove_history_waits_for_terminal_save_and_preserves_unsaved_on_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def start_waiting_removal(
        pool: ThreadPoolExecutor, manager: JobManager, job_id: str
    ) -> Future[list[str]]:
        waiting = Event()
        sampled_deadline = False

        def observe_wait() -> float:
            nonlocal sampled_deadline
            # After computing the deadline, removal only reads the clock if busy.
            if sampled_deadline:
                waiting.set()
            sampled_deadline = True
            return monotonic()

        def remove() -> list[str]:
            with monkeypatch.context() as patches:
                patches.setattr(
                    job_history, "time", SimpleNamespace(monotonic=observe_wait)
                )
                return manager.remove_history([job_id], strict=True)

        removal = pool.submit(remove)
        assert waiting.wait(5)
        assert not removal.done()
        return removal

    # Part 1: removal waits for delayed terminal publication before deleting.
    delayed_dir = tmp_path / "delayed" / "jobs"
    terminal_started, allow_terminal = Event(), Event()

    def delayed_save(directory: Path, record: dict[str, Any]) -> None:
        if directory == delayed_dir and record.get("status") in FINISHED:
            terminal_started.set()
            assert allow_terminal.wait(10)
        save_record(directory, record)

    monkeypatch.setattr(job_history, "save_record", delayed_save)
    manager = JobManager(delayed_dir, config_path=None)
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            job = manager.submit(
                find("example-genome/list"), {"target_root": str(tmp_path)}
            )
            assert terminal_started.wait(10)
            on_disk = read_record(delayed_dir / f"{job.id}.json")
            assert on_disk is not None and not on_disk.done
            removal = start_waiting_removal(pool, manager, job.id)
            allow_terminal.set()
            assert removal.result(timeout=5) == [job.id]
            assert not (delayed_dir / f"{job.id}.json").exists()
            assert not (delayed_dir / f"{job.id}.log").exists()
        finally:
            allow_terminal.set()
            manager.shutdown()

    restarted = JobManager(delayed_dir, config_path=None)
    try:
        assert restarted.summaries() == []
    finally:
        restarted.shutdown()

    # Part 2: save failure returns job_busy and keeps the unsaved job. The next
    # removal starts while the first removal's failed write is still in flight.
    failed_dir = tmp_path / "failed" / "jobs"
    failed_once, retry_started, allow_failed_retry, recovered = (
        Event() for _ in range(4)
    )

    def fail_two_saves(directory: Path, record: dict[str, Any]) -> None:
        terminal = directory == failed_dir and record.get("status") in FINISHED
        if terminal:
            if not failed_once.is_set():
                failed_once.set()
                raise OSError("simulated disk full")
            if not retry_started.is_set():
                retry_started.set()
                assert allow_failed_retry.wait(10)
                raise OSError("simulated disk full")
        save_record(directory, record)
        if terminal:
            recovered.set()

    monkeypatch.setattr(job_history, "save_record", fail_two_saves)
    manager = JobManager(failed_dir, config_path=None)
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            job = manager.submit(
                find("example-genome/list"), {"target_root": str(tmp_path)}
            )
            assert failed_once.wait(10)
            with manager._lock:
                assert manager._lock.wait_for(
                    lambda: job.id not in manager._saving, timeout=5
                )
                assert job.id in manager._unsaved

            # Expire the first removal after it requests a retry, without sleeping.
            ticks = iter((0.0, job_history.REMOVE_BUSY_TIMEOUT_SECONDS))
            with monkeypatch.context() as patches:
                patches.setattr(
                    job_history, "time", SimpleNamespace(monotonic=ticks.__next__)
                )
                with pytest.raises(RequestError) as busy_err:
                    manager.remove_history([job.id], strict=True)
            assert (busy_err.value.status, busy_err.value.code) == (409, "job_busy")
            with manager._lock:
                assert job.id in manager._unsaved
            retained = manager.get(job.id)
            assert retained is not None and retained.status == "succeeded"
            on_disk = read_record(failed_dir / f"{job.id}.json")
            assert on_disk is not None and not on_disk.done

            assert retry_started.wait(10)
            removal = start_waiting_removal(pool, manager, job.id)
            allow_failed_retry.set()
            assert removal.result(timeout=5) == [job.id]
            assert recovered.is_set()
            assert not (failed_dir / f"{job.id}.json").exists()
            assert not (failed_dir / f"{job.id}.log").exists()
        finally:
            allow_failed_retry.set()
            manager.shutdown()

    restarted = JobManager(failed_dir, config_path=None)
    try:
        assert restarted.summaries() == []
    finally:
        restarted.shutdown()

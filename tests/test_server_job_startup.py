"""Server job startup regressions (#1226): a job whose worker starts but
whose bookkeeping then fails must not leave the worker or its slot behind."""

import builtins
import errno
import json
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import psutil
import pytest

from tests.server_helpers import client as client
from tests.server_helpers import work as work
from wgsextract_cli.core.workspace_activity import desktop_data_dir
from wgsextract_cli.server import jobs
from wgsextract_cli.server.jobs import JobManager
from wgsextract_cli.server.operations import find

# A fake worker: it reads its request and marks its outdir as run; a job
# whose outdir ends in "hold" waits for a cancel line. While the file it is given exists,
# it closes its control pipe unread instead and lingers.
_STARTUP_WORKER = (
    "import json, os, sys, time\n"
    "if os.path.exists(sys.argv[1]):\n"
    "    os.close(0)\n"
    "    time.sleep(60)\n"
    "request = json.loads(sys.stdin.readline())\n"
    "open(os.path.join(request['params']['outdir'], 'ran'), 'w').close()\n"
    "if request['params']['outdir'].endswith('hold'):\n"
    '    print(\'{"event":"progress","stage":"ready"}\', flush=True)\n'
    "    sys.stdin.readline()\n"
    "print(json.dumps({'event': 'result', 'result': {'status': 'ok'}}))\n"
)


@pytest.fixture
def worker_processes(monkeypatch):
    workers: list[subprocess.Popen] = []

    class RecordedWorker(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            workers.append(self)

    monkeypatch.setattr(subprocess, "Popen", RecordedWorker)
    return workers


def _outdir(tmp_path, name):
    folder = tmp_path / name
    folder.mkdir()
    return {"outdir": str(folder)}


def test_1226_failing_to_record_a_started_job_frees_its_slot(
    tmp_path, worker_processes
):
    jobs = tmp_path / "jobs"
    worker = [sys.executable, "-c", _STARTUP_WORKER, str(tmp_path / "closed")]
    manager = JobManager(jobs, config_path=None, worker_command=worker)
    op = find("qc/fake-data")
    job_id = "86f82f25-86e5-423f-acec-1c996d97e259"
    try:
        holder = manager.submit(op, _outdir(tmp_path, "hold"))
        events, _ = manager.events(holder.id, 2, 10)
        assert events and events[0]["stage"] == "ready"
        queued = manager.submit(op, _outdir(tmp_path, "queued"), job_id=job_id)
        assert (holder.status, queued.status) == ("running", "queued")
        # Its record can't be written once its worker has started.
        (jobs / f"{job_id}.json.tmp").mkdir()
        manager.cancel(holder.id)
        failed = manager.wait(job_id, 10)
        assert failed is not None and failed.status == "failed"
        assert failed.error is not None
        assert "Could not start the job" in failed.error["message"]
        # Its worker never got the job, so nothing ran in its folder.
        assert not (tmp_path / "queued" / "ran").exists()
        assert (job_id, "failed") in {
            (job["id"], job["status"]) for job in manager.summaries()
        }

        (jobs / f"{job_id}.json.tmp").rmdir()
        later = manager.submit(op, _outdir(tmp_path, "later"))
        done = manager.wait(later.id, 10)
        assert done is not None and done.status == "succeeded"
        assert len(worker_processes) == 3
        # Windows can still report an exited PID while a process handle is open.
        assert all(worker.returncode is not None for worker in worker_processes)
        assert worker_processes[1].wait(timeout=5) != 0
    finally:
        manager.shutdown()
    # Once the disk recovered, the failure was saved too.
    restarted = JobManager(jobs, config_path=None)
    try:
        saved = restarted.get(job_id)
        assert saved is not None and saved.status == "failed"
        assert saved.error is not None
        assert "Could not start the job" in saved.error["message"]
    finally:
        restarted.shutdown()


def test_1226_a_worker_that_closes_its_control_pipe_is_stopped(
    tmp_path, worker_processes
):
    closed = tmp_path / "closed"
    closed.touch()
    manager = JobManager(
        tmp_path / "jobs",
        config_path=None,
        # A request larger than a pipe's buffer: writing it fails once the
        # worker closes the pipe, however soon that is.
        allowed=[str(tmp_path / ("x" * 200) / str(i)) for i in range(1000)],
        worker_command=[sys.executable, "-c", _STARTUP_WORKER, str(closed)],
    )
    op = find("qc/fake-data")
    try:
        job = manager.submit(op, _outdir(tmp_path, "first"))
        failed = manager.wait(job.id, 10)
        assert failed is not None and failed.status == "failed"
        assert failed.error is not None
        assert "Could not start the job" in failed.error["message"]
        assert worker_processes[0].returncode is not None
        assert worker_processes[0].wait(timeout=5) != 0

        closed.unlink()
        later = manager.submit(op, _outdir(tmp_path, "later"))
        done = manager.wait(later.id, 10)
        assert done is not None and done.status == "succeeded"
        assert [(job["id"], job["status"]) for job in manager.summaries()] == [
            (failed.id, "failed"),
            (later.id, "succeeded"),
        ]
    finally:
        manager.shutdown()


def test_1226_a_job_that_cannot_be_recorded_is_refused_without_a_trace(tmp_path):
    jobs = tmp_path / "jobs"
    worker = [sys.executable, "-c", _STARTUP_WORKER, str(tmp_path / "closed")]
    manager = JobManager(jobs, config_path=None, worker_command=worker)
    op = find("qc/fake-data")
    job_id = "86f82f25-86e5-423f-acec-1c996d97e259"
    try:
        (jobs / f"{job_id}.json.tmp").mkdir()
        with pytest.raises(OSError):
            manager.submit(op, _outdir(tmp_path, "first"), job_id=job_id)
        assert manager.summaries() == []

        (jobs / f"{job_id}.json.tmp").rmdir()
        retried = manager.submit(op, _outdir(tmp_path, "again"), job_id=job_id)
        done = manager.wait(retried.id, 10)
        assert done is not None and done.status == "succeeded"
    finally:
        manager.shutdown()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object")
def test_1710_windows_worker_descendants_stop_before_the_job_finishes(tmp_path):
    child_pid = tmp_path / "child"
    worker = """
import json, pathlib, subprocess, sys
sys.stdin.readline()
child = subprocess.Popen(
    [sys.executable, "-c", "from threading import Event; Event().wait(45)"],
    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
)
pathlib.Path(sys.argv[1]).write_text(str(child.pid))
print(json.dumps({'event': 'result', 'result': {'status': 'ok'}}))
"""
    manager = JobManager(
        tmp_path / "jobs",
        config_path=None,
        worker_command=[sys.executable, "-c", worker, str(child_pid)],
    )
    try:
        job = manager.submit(find("qc/fake-data"), _outdir(tmp_path, "shared"))
        done = manager.wait(job.id, 10)
        assert done is not None and done.status == "succeeded"
        pid = int(child_pid.read_text(encoding="utf-8"))
        try:
            child = psutil.Process(pid)
        except psutil.NoSuchProcess:
            return
        try:
            child.wait(timeout=5)
        except psutil.TimeoutExpired:
            child.kill()
            child.wait(timeout=5)
            pytest.fail(
                "The Windows worker's child kept running after the job finished"
            )
    finally:
        manager.shutdown()


def test_1322_admitted_worker_survives_a_refused_move(tmp_path):
    worker = """
import json, pathlib, runpy, sys
marker = pathlib.Path(sys.argv[1])
if marker.exists():
    runpy.run_module("wgsextract_cli.server.worker", run_name="__main__")
else:
    sys.stdin.readline()
    marker.touch()
    print('{"event":"progress","stage":"ready"}', flush=True)
    sys.stdin.readline()
    print(json.dumps({"event": "result", "result": {"status": "ok"}}))
"""
    started = tmp_path / "started"
    manager = JobManager(
        tmp_path / "jobs",
        config_path=None,
        worker_command=[sys.executable, "-c", worker, str(started)],
    )
    op = find("example-genome/download")
    params = {"target_root": str(tmp_path), "dry_run": True}
    move = desktop_data_dir() / "workspace-activity" / f"move-{os.getpid()}-a"
    move.parent.mkdir(parents=True)
    try:
        holder = manager.submit(op, params)
        events, _ = manager.events(holder.id, 2, 10)
        assert events and events[0]["stage"] == "ready"
        queued = manager.submit(op, params)
        assert queued.status == "queued"
        # A mover can briefly publish a marker, but the queued job already
        # owns admission so that move cannot proceed.
        move.touch()
        manager.cancel(holder.id)

        done = manager.wait(queued.id, 20)
        assert done is not None and done.status == "succeeded", manager.log_path(
            queued.id
        ).read_text(encoding="utf-8")
    finally:
        move.unlink(missing_ok=True)
        manager.shutdown()


def test_1710_blocked_spawn_does_not_block_status_or_cancel(tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    spawn = jobs.spawn_worker

    def blocked_spawn(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return spawn(*args, **kwargs)

    monkeypatch.setattr(jobs, "spawn_worker", blocked_spawn)
    manager = JobManager(
        tmp_path / "jobs",
        config_path=None,
        worker_command=[
            sys.executable,
            "-c",
            _STARTUP_WORKER,
            str(tmp_path / "closed"),
        ],
    )
    op = find("qc/fake-data")
    job_id = "86f82f25-86e5-423f-acec-1c996d97e259"
    with ThreadPoolExecutor(max_workers=2) as threads:
        submitted = threads.submit(
            manager.submit, op, _outdir(tmp_path, "first"), job_id=job_id
        )
        try:
            assert entered.wait(10)
            snapshot = threads.submit(manager.get, job_id).result(timeout=3)
            assert snapshot is not None and snapshot.status == "running"
            cancelled = threads.submit(manager.cancel, job_id).result(timeout=3)
            assert cancelled is not None and "cancel_requested" in cancelled.view()
            assert "cancel_requested" not in snapshot.view()
            release.set()
            done = manager.wait(job_id, 10)
            assert done is not None and done.status == "cancelled"
        finally:
            release.set()
            manager.shutdown()
        assert submitted.result(timeout=3).id == job_id
    assert not (tmp_path / "first" / "ran").exists()


def test_1710_shutdown_does_not_wait_for_unpublished_worker(tmp_path, monkeypatch):
    entered, release, reaped = (threading.Event() for _ in range(3))
    spawn = jobs.spawn_worker

    def blocked_spawn(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        worker = spawn(*args, **kwargs)
        wait = worker.wait

        def watch_reap(*args, **kwargs):
            code = wait(*args, **kwargs)
            reaped.set()
            return code

        worker.wait = watch_reap
        return worker

    monkeypatch.setattr(jobs, "spawn_worker", blocked_spawn)
    monkeypatch.setattr(jobs, "CANCEL_GRACE_SECONDS", 1.0)
    monkeypatch.setattr(jobs, "SHUTDOWN_FLUSH_SECONDS", 1.0)
    manager = JobManager(
        tmp_path / "jobs",
        config_path=None,
        worker_command=[
            sys.executable,
            "-c",
            _STARTUP_WORKER,
            str(tmp_path / "closed"),
        ],
    )
    op = find("qc/fake-data")
    with ThreadPoolExecutor(max_workers=2) as threads:
        submitted = threads.submit(manager.submit, op, _outdir(tmp_path, "first"))
        try:
            assert entered.wait(10)
            threads.submit(manager.shutdown).result(timeout=5)
            job = submitted.result(timeout=3)
            done = manager.get(job.id)
            assert done is not None and done.status == "interrupted"
        finally:
            release.set()
            assert reaped.wait(10)
            manager.shutdown()
    assert not (tmp_path / "first" / "ran").exists()


def test_1710_failed_launcher_thread_frees_the_job_slot(tmp_path, monkeypatch):
    manager = JobManager(
        tmp_path / "jobs",
        config_path=None,
        worker_command=[
            sys.executable,
            "-c",
            _STARTUP_WORKER,
            str(tmp_path / "closed"),
        ],
    )
    op = find("qc/fake-data")
    params = _outdir(tmp_path, "shared")

    def refuse_thread(self):
        raise RuntimeError("can't start new thread")

    try:
        with monkeypatch.context() as exhausted:
            exhausted.setattr(threading.Thread, "start", refuse_thread)
            failed = manager.submit(op, params)
        assert failed.status == "failed"
        later = manager.submit(op, params)
        done = manager.wait(later.id, 10)
        assert done is not None and done.status == "succeeded"
    finally:
        manager.shutdown()


def test_1735_blocked_workspace_release_does_not_block_job_records_or_worker_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    worker_processes: list[subprocess.Popen[str]],
) -> None:
    activity = desktop_data_dir() / "workspace-activity"
    activity.mkdir(parents=True)
    entered, release, persisted = (threading.Event() for _ in range(3))
    later_id = "a4a89cb1-6ba0-4bbb-8cb7-c3501c1aed56"
    later_record = tmp_path / "jobs" / f"{later_id}.json"
    unlink = Path.unlink
    replace = os.replace

    def blocked_unlink(path: Path, *args: Any, **kwargs: Any) -> None:
        if (
            path.parent == activity
            and path.name.startswith("use-")
            and not entered.is_set()
        ):
            entered.set()
            assert release.wait(10)
        unlink(path, *args, **kwargs)

    def watch_replace(source: Path, dest: Path, *args: Any, **kwargs: Any) -> None:
        replace(source, dest, *args, **kwargs)
        if (
            dest == later_record
            and json.loads(dest.read_text(encoding="utf-8"))["status"] == "succeeded"
        ):
            persisted.set()

    monkeypatch.setattr(Path, "unlink", blocked_unlink)
    monkeypatch.setattr(os, "replace", watch_replace)
    monkeypatch.setattr(jobs, "CANCEL_GRACE_SECONDS", 0.1)
    monkeypatch.setattr(jobs, "SHUTDOWN_FLUSH_SECONDS", 0.1)
    manager = JobManager(
        tmp_path / "jobs",
        config_path=None,
        max_jobs=2,
        worker_command=[
            sys.executable,
            "-c",
            _STARTUP_WORKER,
            str(tmp_path / "closed"),
        ],
    )
    op = find("qc/fake-data")
    with ThreadPoolExecutor(max_workers=1) as threads:
        try:
            holder = manager.submit(op, _outdir(tmp_path, "hold"))
            events, _ = manager.events(holder.id, 2, 10)
            assert events and events[0]["stage"] == "ready"
            finished = manager.submit(op, _outdir(tmp_path, "finish"))
            assert entered.wait(10)
            manager.submit(op, _outdir(tmp_path, "later"), job_id=later_id)
            assert persisted.wait(5)
            threads.submit(manager.shutdown).result(timeout=3)
            worker_processes[0].wait(timeout=3)
        finally:
            release.set()
            manager.shutdown()
    saved = manager.wait(finished.id, 10)
    assert saved is not None and saved.status == "succeeded"


def test_1710_log_enospc_reaps_worker_and_unblocks_same_folder(
    tmp_path, monkeypatch, worker_processes
):
    entered, fail = threading.Event(), threading.Event()
    job_id = "86f82f25-86e5-423f-acec-1c996d97e259"
    worker = """
import json, pathlib, sys
request = json.loads(sys.stdin.readline())
marker = pathlib.Path(request['params']['outdir']) / 'ran'
if not marker.exists():
    marker.touch()
    print('job log line', flush=True)
    sys.stdin.readline()
print(json.dumps({'event': 'result', 'result': {'status': 'ok'}}))
"""
    manager = JobManager(
        tmp_path / "jobs",
        config_path=None,
        max_jobs=2,
        worker_command=[sys.executable, "-c", worker],
    )
    log_path = manager.log_path(job_id)
    open_file = builtins.open

    class FullLog:
        def __init__(self, stream):
            self.stream = stream

        def __getattr__(self, name):
            return getattr(self.stream, name)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.stream.close()

        def write(self, text):
            if text.startswith("Job:"):
                return self.stream.write(text)
            entered.set()
            assert fail.wait(10)
            raise OSError(errno.ENOSPC, "disk full")

    wrapped = []

    def open_log(path, *args, **kwargs):
        stream = open_file(path, *args, **kwargs)
        if path == log_path and args == ("a",):
            wrapped.append(FullLog(stream))
            return wrapped[-1]
        return stream

    monkeypatch.setattr(builtins, "open", open_log)
    activity = desktop_data_dir() / "workspace-activity"
    activity.mkdir(parents=True)
    op = find("qc/fake-data")
    params = _outdir(tmp_path, "shared")
    try:
        manager.submit(op, params, job_id=job_id)
        assert entered.wait(10)
        queued = manager.submit(op, params)
        assert queued.status == "queued"
        fail.set()
        failed = manager.wait(job_id, 10)
        assert failed is not None and failed.status == "failed"
        assert failed.error and "disk full" in failed.error["message"]
        assert failed.view()["failure"]["reason"] == "disk_full"
        assert wrapped[0].closed and worker_processes[0].returncode is not None
        assert worker_processes[0].wait(timeout=5) != 0
        done = manager.wait(queued.id, 10)
        assert done is not None and done.status == "succeeded"
        assert not list(activity.iterdir())
    finally:
        fail.set()
        manager.shutdown()


def test_1710_http_cancel_conflicts_if_job_finishes_before_cancellation(
    client, work, monkeypatch
):
    result_ready, allow_result = threading.Event(), threading.Event()
    cancel_entered, allow_cancel = threading.Event(), threading.Event()
    spawn, cancel = subprocess.Popen, JobManager.cancel

    class HoldResult:
        def __init__(self, stream):
            self.stream = stream

        def __iter__(self):
            for line in self.stream:
                if json.loads(line).get("event") == "result":
                    result_ready.set()
                    assert allow_result.wait(10)
                yield line

        def close(self):
            self.stream.close()

    def hold_worker_result(command, *args, **kwargs):
        worker = spawn(command, *args, **kwargs)
        if "wgsextract_cli.server.worker" in command:
            worker.stdout = HoldResult(worker.stdout)
        return worker

    def hold_cancel(manager, job_id, **kwargs):
        cancel_entered.set()
        assert allow_cancel.wait(10)
        return cancel(manager, job_id, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", hold_worker_result)
    monkeypatch.setattr(JobManager, "cancel", hold_cancel)
    with ThreadPoolExecutor(max_workers=1) as threads:
        try:
            code, job = client.request(
                "POST", "/ops/example-genome/list", {"target_root": str(work)}
            )
            assert code == 202 and result_ready.wait(10)
            path = f"/jobs/{job['id']}"
            response = threads.submit(client.request, "DELETE", path)
            assert cancel_entered.wait(10)
            allow_result.set()
            status, done = client.request("GET", f"{path}?wait=10")
            assert (status, done["status"]) == (200, "succeeded")
            allow_cancel.set()
            status, error = response.result(timeout=10)
            assert (status, error["error"]["code"]) == (409, "finished")
        finally:
            allow_result.set()
            allow_cancel.set()

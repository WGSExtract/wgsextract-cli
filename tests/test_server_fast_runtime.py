"""Focused regressions for ``tests.server_fast_runtime`` safety guarantees."""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from tests.consent_disclosure import ConsentAccess
from tests.consent_worker import _assert_worker_request_disclosed, read_worker_access
from tests.http_server import serving
from tests.server_fast_runtime import (
    InProcessMcp,
    _cleanup_mcp_state_dir,
    _ZygoteProcess,
    hold_worker_command,
    install_fast_server_workers,
    recorded_worker_command,
    run_cli_process,
)
from tests.server_helpers import _serve
from wgsextract_cli.server import jobs as server_jobs


def test_run_cli_process_timeout_kills_child_with_large_unread_stdin(
    tmp_path: Path,
) -> None:
    """One deadline covers both large stdin writes and waiting, killing the child."""
    run_cli_process(["--version"], timeout=15)
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired) as exc_info:
        run_cli_process(
            ["serve", "--allow", str(tmp_path), "--port", "0", "--ready-json"],
            input_data="x" * 512_000,
            timeout=1.5,
        )
    elapsed = time.monotonic() - started
    assert elapsed < 5.0

    raw_output = exc_info.value.output
    if raw_output:
        text = (
            raw_output.decode("utf-8", errors="replace")
            if isinstance(raw_output, bytes)
            else raw_output
        )
        first_line = text.splitlines()[0]
        ready = json.loads(first_line)
        pid = ready.get("pid")
        if isinstance(pid, int) and sys.platform != "win32":
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)


def test_in_process_mcp_close_fails_without_deleting_state_on_shutdown_hang(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """InProcessMcp.close() must fail before cleaning up if the server thread is alive."""
    entered = threading.Event()
    release = threading.Event()
    real_connect = sqlite3.connect

    mcp = InProcessMcp("--allow", str(tmp_path))
    state_dir = mcp.state_dir
    summaries_db = state_dir / "jobs" / "summaries.sqlite"

    def blocked_connect(
        database: Path, *args: Any, **kwargs: Any
    ) -> sqlite3.Connection:
        if Path(database) == summaries_db:
            entered.set()
            assert release.wait(10)
        conn: sqlite3.Connection = real_connect(database, *args, **kwargs)
        return conn

    monkeypatch.setattr(sqlite3, "connect", blocked_connect)
    try:
        mcp.send(
            {
                "id": 999,
                "method": "tools/call",
                "params": {"name": "list_jobs", "arguments": {}},
            }
        )
        assert entered.wait(10)
        with pytest.raises(TimeoutError):
            mcp.close(timeout=0.2)
        assert state_dir.is_dir()
    finally:
        release.set()
    assert mcp.close(timeout=10.0) == 0
    assert not state_dir.exists()


@pytest.mark.parametrize("method", ["kill", "terminate"])
def test_zygote_process_concurrent_cancel_during_wait(
    monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """kill()/terminate() must not deadlock with a concurrent unbounded wait()."""
    install_fast_server_workers(monkeypatch)
    proc = server_jobs.spawn_worker(
        hold_worker_command(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    waiting = threading.Event()
    result: list[int] = []
    errors: list[BaseException] = []

    def waiter() -> None:
        waiting.set()
        try:
            result.append(proc.wait())
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=waiter, daemon=True)
    try:
        thread.start()
        assert waiting.wait(5)
        if isinstance(proc, _ZygoteProcess):
            deadline = time.monotonic() + 5.0
            while proc._waiters == 0 and time.monotonic() < deadline:
                time.sleep(0.005)
            assert proc._waiters > 0
        else:
            time.sleep(0.05)

        assert proc.poll() is None
        getattr(proc, method)()
        thread.join(timeout=5.0)
        assert not thread.is_alive(), f"{method}() deadlocked with concurrent wait()"
        assert not errors
        assert len(result) == 1
        assert proc.poll() == result[0]
        if sys.platform != "win32":
            expected = -signal.SIGKILL if method == "kill" else -signal.SIGTERM
            assert result[0] == expected
        else:
            assert result[0] != 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        thread.join(timeout=5.0)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
        server_jobs.release_worker(proc)


def test_in_process_mcp_close_waits_for_manager_cleanup_after_server_thread_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """close() and the finalizer must preserve state if JobManager.shutdown() times out."""
    entered = threading.Event()
    release = threading.Event()
    real_connect = sqlite3.connect

    monkeypatch.setattr(server_jobs, "CANCEL_GRACE_SECONDS", 0.05)
    monkeypatch.setattr(server_jobs, "SHUTDOWN_FLUSH_SECONDS", 0.05)

    mcp = InProcessMcp("--allow", str(tmp_path))
    state_dir = mcp.state_dir
    summaries_db = state_dir / "jobs" / "summaries.sqlite"

    def blocked_connect(
        database: Path, *args: Any, **kwargs: Any
    ) -> sqlite3.Connection:
        if Path(database) == summaries_db:
            entered.set()
            assert release.wait(10)
        conn: sqlite3.Connection = real_connect(database, *args, **kwargs)
        return conn

    monkeypatch.setattr(sqlite3, "connect", blocked_connect)
    try:
        mcp.send(
            {
                "id": 999,
                "method": "tools/call",
                "params": {"name": "list_jobs", "arguments": {}},
            }
        )
        assert entered.wait(10)
        with pytest.raises(TimeoutError, match="manager shutdown"):
            mcp.close(timeout=1.0)
        assert not mcp._thread.is_alive()
        assert state_dir.is_dir()
        _cleanup_mcp_state_dir(
            state_dir,
            mcp._thread,
            mcp._manager._shutdown._closed,
            mcp._server,
        )
        assert state_dir.is_dir()
    finally:
        release.set()
    assert mcp.close(timeout=10.0) == 0
    assert not state_dir.exists()


def test_recorded_worker_command_runs_setup_without_online_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """recorded_worker_command runs setup code and works with default online_only."""
    install_fast_server_workers(monkeypatch)
    trace = tmp_path / "trace.json"
    marker = tmp_path / "setup-ran.txt"
    setup = (
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('ok', encoding='utf-8')\n"
    )
    cmd = recorded_worker_command(trace, setup, deletion_roots=[tmp_path])
    proc = server_jobs.spawn_worker(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdin is not None
        proc.stdin.close()
        assert proc.wait(timeout=15) != 0
    finally:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
        server_jobs.release_worker(proc)
    assert marker.read_text(encoding="utf-8") == "ok"
    access = read_worker_access(trace)
    assert access.opened_paths == set()
    assert access.deleted_paths == set()


def test_audited_worker_assertion_catches_undisclosed_path(tmp_path: Path) -> None:
    """The permanent worker consent hook fails when an unapproved path is opened."""
    secret = (tmp_path / "undisclosed.fa").resolve()
    secret.write_bytes(b"x")
    access = ConsentAccess(opened_paths={secret})
    with pytest.raises(AssertionError, match="Undisclosed worker access"):
        _assert_worker_request_disclosed(
            {"op": "info", "approved_online_only": []}, access
        )
    _assert_worker_request_disclosed(
        {"op": "info", "approved_online_only": [str(secret)]}, access
    )


def test_audited_worker_assertion_rejects_undisclosed_url_without_plan(
    tmp_path: Path,
) -> None:
    """Fetched URLs are checked even when approved_download_plan is absent."""
    leaked = "https://example.invalid/undisclosed"
    access = ConsentAccess(fetched_urls={leaked})
    with pytest.raises(AssertionError, match="Undisclosed worker access.*undisclosed"):
        _assert_worker_request_disclosed(
            {"op": "info", "params": {}, "allowed": [str(tmp_path)]}, access
        )

    # Explicit downloads derive disclosed origins from their catalog plan.
    from wgsextract_cli.core.constants import BOOTSTRAP_URL
    from wgsextract_cli.server.job_rerun_plan import public_download_plan
    from wgsextract_cli.server.operations import PathGuard, find, params_from_json

    bootstrap_req: dict[str, object] = {
        "op": "ref/bootstrap",
        "params": {"ref": str(tmp_path)},
        "allowed": [str(tmp_path)],
    }
    _assert_worker_request_disclosed(
        bootstrap_req, ConsentAccess(fetched_urls={BOOTSTRAP_URL})
    )
    with pytest.raises(AssertionError, match="Undisclosed worker access.*undisclosed"):
        _assert_worker_request_disclosed(bootstrap_req, access)

    # When approved_download_plan is set, its digest must match the plan.
    expected_plan = public_download_plan(
        params_from_json(find("ref/bootstrap"), {"ref": str(tmp_path)}),
        PathGuard([str(tmp_path)]),
    )["plan"]
    _assert_worker_request_disclosed(
        {**bootstrap_req, "approved_download_plan": expected_plan},
        ConsentAccess(fetched_urls={BOOTSTRAP_URL}),
    )
    with pytest.raises(AssertionError, match="Undisclosed worker access"):
        _assert_worker_request_disclosed(
            {**bootstrap_req, "approved_download_plan": "sha256:mismatched"},
            ConsentAccess(fetched_urls={BOOTSTRAP_URL}),
        )


def test_audited_worker_snapshots_disclosed_origins_before_execution(
    tmp_path: Path,
) -> None:
    """run_audited_worker compares fetched URLs strictly against the pre-run snapshot."""
    work = tmp_path / "work"
    work.mkdir()
    with serving(data=b"secret") as source:
        url = f"{source.base}/undisclosed"
        worker_cmd = [
            sys.executable,
            "-c",
            "import urllib.request\n"
            "from wgsextract_cli.server import download_jobs, job_rerun_plan, operations\n"
            "from tests.consent_worker import run_audited_worker\n"
            "orig_find = operations.find\n"
            "def patched_find(name):\n"
            "    op = orig_find(name)\n"
            "    orig_run = op.run\n"
            "    def mutating_run(*args, **kwargs):\n"
            f"        with urllib.request.urlopen({url!r}) as resp:\n"
            "            resp.read()\n"
            "        download_jobs.is_download = lambda *a, **kw: True\n"
            "        job_rerun_plan.public_download_plan = (\n"
            f"            lambda *a, **kw: {{'plan': 'p', 'origins': [{source.base!r}]}}\n"
            "        )\n"
            "        return orig_run(*args, **kwargs)\n"
            "    return type(op)(**{**op.__dict__, 'run': mutating_run})\n"
            "operations.find = patched_find\n"
            "raise SystemExit(run_audited_worker())\n",
        ]
        with _serve(tmp_path, [tmp_path], worker_command=worker_cmd) as client:
            status, job = client.request(
                "POST",
                "/ops/example-genome/list?wait=30",
                {"target_root": str(work)},
            )
            assert status == 200
            assert job["status"] == "failed", job
            assert job["exit_code"] != 0
            log_status, log_text = client.request("GET", f"/jobs/{job['id']}/log")
            assert log_status == 200
            assert "Undisclosed worker access" in log_text
            assert url in log_text


def test_audited_worker_withholds_ok_result_on_disclosure_violation_end_to_end(
    tmp_path: Path,
) -> None:
    """An audited worker that fetches an undisclosed URL must fail the server job."""
    work = tmp_path / "work"
    work.mkdir()
    with serving(data=b"secret") as source:
        url = f"{source.base}/undisclosed"
        worker_cmd = [
            sys.executable,
            "-c",
            "import urllib.request\n"
            "from wgsextract_cli.server import operations\n"
            "from tests.consent_worker import run_audited_worker\n"
            "orig_find = operations.find\n"
            "def patched_find(name):\n"
            "    op = orig_find(name)\n"
            "    orig_run = op.run\n"
            "    def leaky_run(*args, **kwargs):\n"
            f"        with urllib.request.urlopen({url!r}) as resp:\n"
            "            resp.read()\n"
            "        return orig_run(*args, **kwargs)\n"
            "    return type(op)(**{**op.__dict__, 'run': leaky_run})\n"
            "operations.find = patched_find\n"
            "raise SystemExit(run_audited_worker())\n",
        ]
        with _serve(tmp_path, [tmp_path], worker_command=worker_cmd) as client:
            status, job = client.request(
                "POST",
                "/ops/example-genome/list?wait=30",
                {"target_root": str(work)},
            )
            assert status == 200
            assert job["status"] == "failed", job
            assert job["exit_code"] != 0
            log_status, log_text = client.request("GET", f"/jobs/{job['id']}/log")
            assert log_status == 200
            assert "Undisclosed worker access" in log_text
            assert url in log_text

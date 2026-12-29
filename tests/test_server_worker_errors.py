"""Worker startup and parameter failures emit structured results while preserving tracebacks."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import textwrap
import threading
from pathlib import Path
from typing import Any

import pytest

from wgsextract_cli.api._runtime import CancelToken
from wgsextract_cli.server import worker
from wgsextract_cli.server.operations import find
from wgsextract_cli.server.request_errors import RequestError


def _run_in_process(
    request: dict[str, Any],
    capsys: pytest.CaptureFixture[str],
    *,
    cancel_stream: str = "",
) -> tuple[int, list[dict[str, Any]], str]:
    r_fd, w_fd = os.pipe()
    control_in = os.fdopen(r_fd, "r", encoding="utf-8")
    control_writer = os.fdopen(w_fd, "w", encoding="utf-8")
    out = io.StringIO()
    try:
        if cancel_stream:
            control_writer.write(cancel_stream)
            control_writer.flush()
        exit_code = worker._run(request, control_in, out)
    finally:
        control_writer.close()
        control_in.close()
    events = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
    captured = capsys.readouterr()
    return exit_code, events, captured.err


def _run_worker_subprocess(
    request: dict[str, Any],
    *,
    env: dict[str, str] | None = None,
    command: list[str] | None = None,
    cancel_after_request: bool = False,
    timeout: float = 30,
) -> tuple[int, list[dict[str, Any]], str]:
    proc = subprocess.Popen(
        command
        if command is not None
        else [sys.executable, "-m", "wgsextract_cli.server.worker"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=env,
    )
    assert proc.stdin is not None
    assert proc.stdout is not None
    assert proc.stderr is not None

    # Keep stdin open until the result line arrives, matching wgsextractd,
    # while bounding pipe reads and exit with a watchdog.
    timed_out = threading.Event()

    def _kill_stalled() -> None:
        timed_out.set()
        if proc.poll() is None:
            proc.kill()

    watchdog = threading.Timer(timeout, _kill_stalled)
    watchdog.start()
    try:
        payload = json.dumps(request) + "\n"
        if cancel_after_request:
            payload += "cancel\n"
        proc.stdin.write(payload)
        proc.stdin.flush()
        stdout_lines: list[str] = []
        for line in proc.stdout:
            if line.strip():
                stdout_lines.append(line)
            if '"event": "result"' in line or '"event":"result"' in line:
                break
        proc.stdin.close()
        rest_out, stderr = proc.communicate(timeout=timeout)
        for line in rest_out.splitlines():
            if line.strip():
                stdout_lines.append(line)
    finally:
        watchdog.cancel()
        if proc.poll() is None:
            proc.kill()
            proc.communicate(timeout=5)
    assert not timed_out.is_set(), "worker subprocess timed out"
    events = [json.loads(line) for line in stdout_lines]
    return proc.returncode, events, stderr


def test_missing_required_param_emits_structured_error_and_logs_traceback(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code, events, stderr = _run_in_process({"op": "inspect", "params": {}}, capsys)
    assert exit_code == 0
    assert len(events) == 1
    assert events[0]["event"] == "result"
    result = events[0]["result"]
    assert result["status"] == "failed"
    assert result["exit_code"] == 2
    assert result["error"]["kind"] == "usage"
    assert result["error"]["code"] == "usage"
    assert result["error"]["message"] == "Missing required parameter(s): input."
    assert "Traceback (most recent call last):" in stderr
    assert "Missing required parameter(s): input." in stderr


def test_unknown_operation_emits_structured_error_and_logs_traceback(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code, events, stderr = _run_in_process(
        {"op": "no/such-operation", "params": {}}, capsys
    )
    assert exit_code == 0
    assert len(events) == 1
    result = events[0]["result"]
    assert result["status"] == "failed"
    assert result["error"]["code"] == "unknown_op"
    assert "no/such-operation" in result["error"]["message"]
    assert "Traceback (most recent call last):" in stderr


def test_changed_download_plan_emits_structured_error_and_logs_traceback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    reads = tmp_path / "sample.fastq"
    reads.write_text("@r1\nACTG\n+\nIIII\n", encoding="utf-8")

    monkeypatch.setattr(
        "wgsextract_cli.server.job_rerun_plan.public_download_plan",
        lambda _params, _guard: {"plan": "different-digest", "origins": []},
    )
    exit_code, events, stderr = _run_in_process(
        {
            "op": "inspect",
            "params": {"input": str(reads)},
            "allowed": [str(tmp_path)],
            "approved_download_plan": "expected-digest",
        },
        capsys,
    )
    assert exit_code == 0
    assert len(events) == 1
    result = events[0]["result"]
    assert result["status"] == "failed"
    assert result["error"]["kind"] == "usage"
    assert result["error"]["code"] == "usage"
    assert (
        result["error"]["message"]
        == "The public download changed before it started; review it again."
    )
    assert "Traceback (most recent call last):" in stderr


def test_destination_check_preserves_request_error_code_and_logs_traceback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    reads = tmp_path / "sample.fastq"
    reads.write_text("@r1\nACTG\n+\nIIII\n", encoding="utf-8")

    def bad_output(*_args: Any, **_kwargs: Any) -> Any:
        raise RequestError(400, "usage", "'outdir' must not contain a '..' component.")

    monkeypatch.setattr(
        "wgsextract_cli.server.operations.resolved_fastq_outputs", bad_output
    )
    exit_code, events, stderr = _run_in_process(
        {
            "op": "inspect",
            "params": {"input": str(reads)},
            "allowed": [str(tmp_path)],
        },
        capsys,
    )
    assert exit_code == 0
    assert len(events) == 1
    result = events[0]["result"]
    assert result["status"] == "failed"
    assert result["error"]["kind"] == "usage"
    assert result["error"]["code"] == "usage"
    assert "must not contain" in result["error"]["message"]
    assert "Traceback (most recent call last):" in stderr


def test_cancelled_startup_exception_emits_cancelled_not_failed(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cancelled_seen = threading.Event()

    class _TrackedCancelToken(CancelToken):
        def cancel(self) -> None:
            super().cancel()
            cancelled_seen.set()

    def slow_find(_name: str) -> Any:
        cancelled_seen.wait(timeout=2.0)
        raise RuntimeError("interrupted startup")

    monkeypatch.setattr("wgsextract_cli.api._runtime.CancelToken", _TrackedCancelToken)
    monkeypatch.setattr("wgsextract_cli.server.operations.find", slow_find)

    exit_code, events, _stderr = _run_in_process(
        {"op": "inspect", "params": {}},
        capsys,
        cancel_stream="cancel\n",
    )
    assert exit_code == 0
    assert len(events) == 1
    result = events[0]["result"]
    assert result["status"] == "cancelled"
    assert result["exit_code"] == 130
    assert result["error"]["kind"] == "cancelled"


def test_unexpected_runtime_exception_emits_structured_error_and_logs_traceback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    reads = tmp_path / "sample.fastq"
    reads.write_text("@r1\nACTG\n+\nIIII\n", encoding="utf-8")
    real_op = find("inspect")

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("boom during startup")

    monkeypatch.setattr(
        "wgsextract_cli.server.operations.find",
        lambda _name: type(real_op)(real_op.name, real_op.params, boom, real_op.kind),
    )
    exit_code, events, stderr = _run_in_process(
        {"op": "inspect", "params": {"input": str(reads)}}, capsys
    )
    assert exit_code == 0
    result_events = [ev for ev in events if ev.get("event") == "result"]
    assert len(result_events) == 1
    result = result_events[0]["result"]
    assert result["status"] == "failed"
    assert result["exit_code"] == 1
    assert result["error"]["kind"] == "failure"
    assert result["error"]["code"] == "failure"
    assert result["error"]["message"] == "boom during startup"
    assert "Traceback (most recent call last):" in stderr
    assert "RuntimeError: boom during startup" in stderr


def test_worker_subprocess_emits_clean_jsonl_result_on_request_error() -> None:
    returncode, events, stderr = _run_worker_subprocess({"op": "inspect", "params": {}})
    assert returncode == 0, stderr
    assert len(events) == 1
    assert events[0]["event"] == "result"
    error = events[0]["result"]["error"]
    assert error["code"] == "usage"
    assert error["message"] == "Missing required parameter(s): input."
    assert "Traceback (most recent call last):" in stderr
    assert "Missing required parameter(s): input." in stderr


def test_worker_subprocess_emits_structured_error_on_lost_workspace_lease(
    tmp_path: Path,
) -> None:
    env = dict(os.environ)
    env["XDG_DATA_HOME"] = str(tmp_path / "xdg-data")
    env["LOCALAPPDATA"] = str(tmp_path / "local-app-data")
    returncode, events, stderr = _run_worker_subprocess(
        {
            "op": "inspect",
            "params": {},
            "workspace_lease": "use-999999-00000000-0000-4000-8000-000000000000",
        },
        env=env,
    )
    assert returncode == 0, stderr
    assert len(events) == 1
    assert events[0]["event"] == "result"
    result = events[0]["result"]
    assert result["status"] == "failed"
    assert result["error"]["code"] == "failure"
    assert "workspace lease" in result["error"]["message"].lower()
    assert "Traceback (most recent call last):" in stderr


@pytest.mark.parametrize(
    "cancel_first", [False, True], ids=["lease-first", "cancel-first"]
)
def test_worker_lost_lease_respects_observed_cancellation(cancel_first):
    script = textwrap.dedent(
        f"""
        import threading
        from wgsextract_cli.core import workspace_activity
        from wgsextract_cli.server import worker

        cancel_first = {cancel_first!r}
        release_cancel = threading.Event()
        observed_cancel = threading.Event()
        real_workspace_use = workspace_activity.workspace_use

        class ObservedThread(threading.Thread):
            def run(self):
                if not cancel_first:
                    assert release_cancel.wait(5), "cancel watcher was not released"
                try:
                    super().run()
                finally:
                    observed_cancel.set()

        def workspace_use(lease):
            if cancel_first:
                assert observed_cancel.wait(5), "cancel was not observed before lease validation"
            return real_workspace_use(lease)

        # Main starts its control watcher through this public thread boundary.
        # The real watcher and private pipes run unchanged in this process.
        threading.Thread = ObservedThread
        workspace_activity.workspace_use = workspace_use
        try:
            rc = worker.main()
        finally:
            release_cancel.set()
            assert observed_cancel.wait(5), "cancel watcher did not finish"
        raise SystemExit(rc)
        """
    )
    request = {
        "op": "inspect",
        "params": {},
        "workspace_lease": "use-999999-00000000-0000-4000-8000-000000000000",
    }
    returncode, events, stderr = _run_worker_subprocess(
        request,
        command=[sys.executable, "-c", script],
        cancel_after_request=True,
        timeout=15,
    )
    assert returncode == 0, stderr
    [event] = events
    assert event["event"] == "result"
    result = event["result"]
    if cancel_first:
        assert result["status"] == "cancelled"
        assert result["exit_code"] == 130
        assert result["error"]["kind"] == "cancelled"
    else:
        assert result["status"] == "failed"
        assert result["exit_code"] == 1
        assert result["error"]["code"] == "failure"
        assert "workspace lease" in result["error"]["message"].lower()

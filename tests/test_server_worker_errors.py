"""Worker startup and parameter failures emit structured results while preserving tracebacks."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from wgsextract_cli.server import worker
from wgsextract_cli.server.operations import find


def _run_in_process(
    request: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> tuple[int, list[dict[str, Any]], str]:
    control_in = io.StringIO("")
    out = io.StringIO()
    exit_code = worker._run(request, control_in, out)
    events = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
    captured = capsys.readouterr()
    return exit_code, events, captured.err


def test_missing_required_param_emits_structured_error_and_logs_traceback(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code, events, stderr = _run_in_process(
        {"op": "fastq/info", "params": {}}, capsys
    )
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
            "op": "fastq/info",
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


def test_unexpected_runtime_exception_emits_structured_error_and_logs_traceback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    reads = tmp_path / "sample.fastq"
    reads.write_text("@r1\nACTG\n+\nIIII\n", encoding="utf-8")
    real_op = find("fastq/info")

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("boom during startup")

    monkeypatch.setattr(
        "wgsextract_cli.server.operations.find",
        lambda _name: type(real_op)(real_op.name, real_op.params, boom, real_op.kind),
    )
    exit_code, events, stderr = _run_in_process(
        {"op": "fastq/info", "params": {"input": str(reads)}}, capsys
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
    payload = json.dumps({"op": "fastq/info", "params": {}}) + "\n"
    proc = subprocess.run(
        [sys.executable, "-m", "wgsextract_cli.server.worker"],
        input=payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert len(lines) == 1
    envelope = json.loads(lines[0])
    assert envelope["event"] == "result"
    error = envelope["result"]["error"]
    assert error["code"] == "usage"
    assert error["message"] == "Missing required parameter(s): input."
    assert "Traceback (most recent call last):" in proc.stderr
    assert "Missing required parameter(s): input." in proc.stderr

"""Focused regressions for ``tests.server_fast_runtime`` safety guarantees."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from tests.server_fast_runtime import InProcessMcp, run_cli_process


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

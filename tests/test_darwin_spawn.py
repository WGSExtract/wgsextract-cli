"""Children started by tests/darwin_spawn.py match those CPython forks."""

import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests import darwin_spawn

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="macOS posix_spawn")

_REPORT = """
import json, os, signal, sys
files = []
for fd in range(256):
    try:
        os.fstat(fd)
    except OSError:
        continue
    files.append(fd)
json.dump(
    {
        "files": files,
        "cwd": os.getcwd(),
        "env": os.environ.get("SPAWN_CHECK"),
        "leader": [os.getsid(0) == os.getpid(), os.getpgrp() == os.getpid()],
        "sigpipe": signal.getsignal(signal.SIGPIPE) is signal.SIG_IGN,
        "args": sys.argv[1:],
    },
    sys.stdout,
)
"""


def test_2297_spawned_children_match_forked_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    installed: Any = subprocess._fork_exec  # type: ignore[attr-defined]
    real: Any = __import__("_posixsubprocess").fork_exec
    calls: list[str] = []

    def counted(*args: Any) -> int:
        calls.append("fork")
        return int(real(*args))

    spawner = darwin_spawn._spawner(counted)
    assert installed is not real, "conftest installs posix_spawn"
    # -S: neither child may start with a different sys.path or site hook.
    command = [sys.executable, "-S", "-c", _REPORT, "é", "two words"]
    leaked, shared = os.pipe()
    os.set_inheritable(leaked, True)
    monkeypatch.setenv("SPAWN_CHECK", "inherited")
    previous = signal.getsignal(signal.SIGPIPE)
    signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    options: list[dict[str, Any]] = [
        {},
        {"start_new_session": True},
        {"process_group": 0},
        {"cwd": tmp_path, "env": {**os.environ, "SPAWN_CHECK": "given"}},
        {"pass_fds": (shared,), "stderr": subprocess.STDOUT},
        {"restore_signals": False, "stdin": subprocess.DEVNULL},
    ]
    try:
        for option in options:
            reports = []
            for starter in (real, spawner):
                monkeypatch.setattr(subprocess, "_fork_exec", starter)
                reports.append(json.loads(subprocess.check_output(command, **option)))
            assert reports[0] == reports[1], option
            assert leaked not in reports[1]["files"]
        assert calls == [], "every option above is covered without a fork"

        for bad, error in (
            (["/nonexistent/tool"], FileNotFoundError),
            ([str(tmp_path)], PermissionError),
        ):
            with pytest.raises(error, match=bad[0]):
                subprocess.run(bad, check=False)
        with pytest.raises(FileNotFoundError, match="missing-folder"):
            subprocess.run(command, cwd=tmp_path / "missing-folder", check=False)
        assert calls == ["fork"] * 3, "CPython reports what could not start"
    finally:
        signal.signal(signal.SIGPIPE, previous)
        os.close(leaked)
        os.close(shared)

"""Runtime discovery must not mistake a Store alias for a working runtime."""

import json
import os
import time
from pathlib import Path

import psutil
import pytest

from tests.fake_tool_launchers import python_tool
from wgsextract_cli.core.runtime_discovery import find_runtime, require_runtime


def test_runtime_discovery_skips_unusable_candidate(monkeypatch, tmp_path: Path):
    bad = python_tool(tmp_path, "python3", "raise SystemExit(9)\n")
    good = python_tool(tmp_path, "python", "raise SystemExit(0)\n")
    monkeypatch.setenv("PATH", str(tmp_path))
    names = (bad.name, good.name)
    assert find_runtime(*names) == str(good)


def test_runtime_discovery_missing_diagnostic(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("PATH", str(tmp_path))
    assert find_runtime("python3", "python") is None
    with pytest.raises(FileNotFoundError, match="^No working runtime found "):
        require_runtime("python3", "python")


def test_runtime_discovery_caches_startup(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(time, "monotonic_ns", lambda: 59_000_000_000)
    calls = tmp_path / "calls"
    tool = python_tool(
        tmp_path,
        "python",
        f"from pathlib import Path\nwith Path({str(calls)!r}).open('a') as f: f.write('call\\n')\n",
    )
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ.get("PATH", ""))
    assert find_runtime(tool.name) == str(tool)
    assert find_runtime(tool.name) == str(tool)
    assert calls.read_text() == "call\n"


def test_runtime_discovery_keeps_slow_first_choice(monkeypatch, tmp_path: Path):
    slow = python_tool(tmp_path, "python3", "import time\ntime.sleep(10)\n")
    marker = tmp_path / "fallback-started"
    fast = python_tool(
        tmp_path, "python", f"from pathlib import Path\nPath({str(marker)!r}).touch()\n"
    )
    monkeypatch.setenv("PATH", str(tmp_path))
    assert find_runtime(slow.name, fast.name) == str(slow)
    assert not marker.exists()


def test_runtime_discovery_tries_later_path_entry(monkeypatch, tmp_path: Path):
    bad = python_tool(tmp_path / "bad", "python", "raise SystemExit(9)\n")
    good = python_tool(tmp_path / "good", "python", "raise SystemExit(0)\n")
    monkeypatch.setenv("PATH", os.pathsep.join((str(bad.parent), str(good.parent))))
    assert find_runtime(good.name) == str(good)


def test_runtime_discovery_keeps_relative_path_entries(monkeypatch, tmp_path: Path):
    tool = python_tool(tmp_path / "bin", "python", "raise SystemExit(0)\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", "bin")
    found = find_runtime("python")
    assert found is not None
    assert Path(found) == tool


def test_powershell_skips_relative_directories(monkeypatch, tmp_path: Path):
    python_tool(tmp_path / "bin", "pwsh", "raise SystemExit(0)\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", "bin")
    assert find_runtime("pwsh") is None


@pytest.mark.skipif(os.name != "nt", reason="Windows executable lookup")
def test_windows_powershell_ignores_batch_files_and_current_directory(
    monkeypatch, tmp_path: Path
):
    import shutil

    real = shutil.which("powershell.exe")
    assert real is not None
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for extension in ("cmd", "bat"):
        (bindir / f"pwsh.{extension}").write_text("@exit /b 0\n")
    shutil.copyfile(real, tmp_path / "pwsh.exe")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", str(bindir))
    assert find_runtime("pwsh") is None


def test_runtime_discovery_timeout_is_inconclusive_and_retried(
    monkeypatch, tmp_path: Path
):
    calls = tmp_path / "calls"
    tool = python_tool(
        tmp_path,
        "python",
        f"""from pathlib import Path
import json, psutil, subprocess, sys, time
p = Path({str(calls)!r})
if not p.exists():
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(10)'])
    p.write_text(json.dumps([child.pid, psutil.Process(child.pid).create_time()]))
    time.sleep(10)
p.write_text('ready')
""",
    )
    monkeypatch.setenv("PATH", str(tmp_path))
    assert find_runtime(tool.name) == str(tool)
    pid, created = json.loads(calls.read_text())
    try:
        child = psutil.Process(pid)
        # Cleanup can free this PID for another process before we observe it.
        assert child.create_time() != created or child.status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        pass
    assert find_runtime(tool.name) == str(tool)
    assert calls.read_text() == "ready"


def test_runtime_discovery_respects_caller_cancellation(monkeypatch, tmp_path: Path):
    from wgsextract_cli.core.execution_context import bound
    from wgsextract_cli.core.operation_signals import Cancelled, CancelToken

    tool = python_tool(tmp_path, "python", "raise SystemExit(0)\n")
    monkeypatch.setenv("PATH", str(tmp_path))
    token = CancelToken()
    token.cancel()
    with bound(cancel=token), pytest.raises(Cancelled):
        find_runtime(tool.name)


def test_tool_lookup_retries_after_missing_runtime(monkeypatch, tmp_path: Path):
    from wgsextract_cli.core.dependencies import clear_tool_caches, get_tool_path

    monkeypatch.setenv("PATH", str(tmp_path))
    clear_tool_caches()
    assert get_tool_path("python") is None
    tool = python_tool(tmp_path, "python", "raise SystemExit(0)\n")
    assert Path(get_tool_path("python")) == tool


def test_runtime_on_path_does_not_probe_broken_tools(monkeypatch, tmp_path: Path):
    from wgsextract_cli.core.runtime_discovery import runtime_on_path

    marker = tmp_path / "started"
    tool = python_tool(
        tmp_path,
        "python",
        f"from pathlib import Path\nPath({str(marker)!r}).touch()\nraise SystemExit(9)\n",
    )
    monkeypatch.setenv("PATH", str(tmp_path))
    assert runtime_on_path(tool.name) == str(tool)
    assert not marker.exists()
    with pytest.raises(FileNotFoundError, match="^No working runtime found"):
        require_runtime(tool.name)
    assert marker.is_file()

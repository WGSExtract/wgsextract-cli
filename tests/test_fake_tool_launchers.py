"""Test launchers must match the real host, not the platform being simulated."""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

from tests.fake_tool_launchers import (
    HOST_IS_WINDOWS_ARM64,
    expose_tool_fakes,
    python_tool,
    require_bare_name_fakes,
)
from wgsextract_cli.core.windows_arm64 import assert_arm64_pe


@pytest.mark.skipif(os.name != "nt", reason="requires a native Windows host")
def test_1406_linux_simulation_still_skips_bare_name_fakes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(pytest.skip.Exception):
        require_bare_name_fakes()


def test_1406_fake_tool_is_runnable_after_platform_simulation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as platform_patch:
        platform_patch.setattr(sys, "platform", "linux" if os.name == "nt" else "win32")
        python_tool(tmp_path, "answer", "print(42)")
    monkeypatch.setenv("PATHEXT", ".EXE")
    expose_tool_fakes(monkeypatch, tmp_path, "answer")
    launcher = shutil.which("answer")
    assert launcher is not None
    assert (
        subprocess.check_output([launcher], text=True, encoding="utf-8").strip() == "42"
    )


@pytest.mark.skipif(
    not HOST_IS_WINDOWS_ARM64, reason="native Windows ARM64 launcher contract"
)
def test_native_python_tool_preserves_argv_stdio_and_exit(tmp_path: Path):
    tool = python_tool(
        tmp_path / "spaces and 東京",
        "fake",
        """
import json, sys
sys.stdout.buffer.write(json.dumps(sys.argv[1:], ensure_ascii=False).encode('utf-8'))
sys.stderr.buffer.write(sys.stdin.buffer.read())
raise SystemExit(37)
""",
    )
    assert_arm64_pe(tool)
    args = ["", "two words", 'a"b', "back\\slash\\", "東京🧬", "&|%!"]
    result = subprocess.run(
        [str(tool), *args], input=b"\x00\xff\n", capture_output=True, timeout=10
    )
    assert result.returncode == 37
    assert json.loads(result.stdout) == args
    assert result.stderr == b"\x00\xff\n"


@pytest.mark.skipif(
    not HOST_IS_WINDOWS_ARM64, reason="native Windows ARM64 launcher contract"
)
def test_native_python_tool_kill_stops_child_and_grandchild(tmp_path: Path):
    ready = tmp_path / "ready.json"
    tool = python_tool(
        tmp_path,
        "tree",
        f"""
import json, os, subprocess, sys, time
from pathlib import Path
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
staged = Path({str(ready.with_suffix(".tmp"))!r})
staged.write_text(json.dumps([os.getpid(), child.pid]))
staged.replace({str(ready)!r})
time.sleep(60)
""",
    )
    process = subprocess.Popen([str(tool)])
    children = []
    try:
        deadline = time.monotonic() + 10
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready.exists(), "Python and its child did not start"
        children = [psutil.Process(pid) for pid in json.loads(ready.read_text())]
        process.kill()
        process.wait(timeout=10)
        _, alive = psutil.wait_procs(children, timeout=10)
        assert alive == []
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)
        for child in children:
            if child.is_running():
                child.kill()


def test_python_tool_replaces_every_launcher_form(tmp_path: Path):
    launchers = {tmp_path / ("answer" + suffix) for suffix in ("", ".cmd", ".exe")}
    for stale in launchers:
        stale.write_bytes(b"stale launcher")
    replacement = python_tool(tmp_path, "answer", "print(42)")
    assert {path for path in launchers if path.exists()} == {replacement}
    assert subprocess.check_output([str(replacement)], text=True, timeout=10) == "42\n"

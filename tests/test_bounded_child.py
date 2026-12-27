"""A hung child process must not outlive its test (#2977)."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import psutil
import pytest

from tests import bounded_child
from tests.bounded_child import run_child
from tests.timeout_guard import remaining_test_time

ROOT = Path(__file__).resolve().parents[1]
# Any other `python -m` command starts normally.
_HANGING_MODULE = """
import os, sys, time
if sys.orig_argv[1:3] == ["-m", {module!r}]:
    with open({pid_file!r} + ".tmp", "w") as stream:
        stream.write(str(os.getpid()))
    os.replace({pid_file!r} + ".tmp", {pid_file!r})
    time.sleep(600)
"""
_LEAVES_A_DESCENDANT = """
import subprocess, sys
sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
with open(sys.argv[1], "w") as stream:
    stream.write(str(sleeper.pid))
"""


def _alive(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


@pytest.mark.parametrize(
    ("module", "test"),
    [
        (
            "tests.dependency_scan",
            "tests/test_command_needs.py::test_declared_tools_are_those_the_command_uses",
        ),
        ("mypy", "tests/test_query_documents.py"),
    ],
)
def test_2977_a_hung_child_is_stopped_before_its_tests_deadline(
    tmp_path: Path, module: str, test: str
) -> None:
    pid_file = tmp_path / "child.pid"
    hook = tmp_path / "hook"
    hook.mkdir()
    (hook / "sitecustomize.py").write_text(
        _HANGING_MODULE.format(module=module, pid_file=str(pid_file)), encoding="utf-8"
    )
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("PYTEST_", "COV_"))
    }
    env["PYTHONPATH"] = str(hook)
    nested = run_child(
        [
            sys.executable,
            *("-m", "pytest", "-q", "-p", "no:cacheprovider", "--test-timeout=10"),
            f"--basetemp={tmp_path / 'nested'}",
            test,
        ],
        cwd=ROOT,
        env=env,
    )
    output = nested.stdout + nested.stderr
    assert pid_file.is_file(), output
    pid = int(pid_file.read_text(encoding="utf-8"))
    survived = _alive(pid)
    if survived:
        psutil.Process(pid).kill()
    assert not survived, output
    assert nested.returncode == pytest.ExitCode.TESTS_FAILED, output
    assert f"-m {module}" in output and "and was stopped" in output
    assert "exiting worker" not in output


def test_2977_a_descendant_is_stopped_after_its_parent_exited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The child ends at once; its descendant keeps the child's output pipes open.
    monkeypatch.setattr(bounded_child, "remaining_test_time", lambda: 8.0)
    pid_file = tmp_path / "descendant.pid"
    with pytest.raises(pytest.fail.Exception, match="and was stopped"):
        run_child([sys.executable, "-c", _LEAVES_A_DESCENDANT, str(pid_file)])

    descendant = int(pid_file.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 5
    while (survived := _alive(descendant)) and time.monotonic() < deadline:
        time.sleep(0.05)
    if survived:
        psutil.Process(descendant).kill()
    assert not survived


def test_2977_a_child_may_use_the_time_its_test_has_left() -> None:
    before = remaining_test_time()
    child = run_child([sys.executable, "-c", "print('done')"])
    after = remaining_test_time()

    assert (child.returncode, child.stdout.strip()) == (0, "done")
    assert before is None or (after is not None and 0 < after < before)

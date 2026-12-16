from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest
import tomllib
import yaml

CI_POLICY = True

REPO_ROOT = Path(__file__).resolve().parents[1]
GUI_NEXT_PACKAGE = REPO_ROOT / "gui" / "next" / "package.json"
GUI_CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "gui-ci.yml"
PYPROJECT_TOML = REPO_ROOT / "pyproject.toml"

MAX_NODE_TEST_TIMEOUT_MS = 300_000
MAX_FAULTHANDLER_TIMEOUT_S = 600

_TEST_TIMEOUT_FLAG_RE = re.compile(r"--test-timeout(?:=|\s+)(\d+)\b")


def _extract_node_test_timeout_ms(command: str) -> int | None:
    match = _TEST_TIMEOUT_FLAG_RE.search(command)
    return int(match.group(1)) if match is not None else None


def _run_pytest_with_conftest(
    test_file: Path, *extra_args: str, timeout: float = 15.0
) -> tuple[subprocess.CompletedProcess[str], float]:
    start = time.monotonic()
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "--no-header",
            "-c",
            str(PYPROJECT_TOML),
            "-p",
            "tests.conftest",
            "-o",
            "addopts=",
            *extra_args,
            str(test_file),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
    )
    return result, time.monotonic() - start


def test_2762_gui_next_package_scripts_bound_node_test_timeout() -> None:
    package = json.loads(GUI_NEXT_PACKAGE.read_text(encoding="utf-8"))
    scripts: dict[str, str] = package["scripts"]
    expected_scripts = {
        "test",
        "test:browser",
        "test:browser:fast",
        "test:browser:webkit",
    }
    assert expected_scripts.issubset(scripts)

    node_test_scripts = {
        name: cmd
        for name, cmd in scripts.items()
        if "node " in cmd and re.search(r"(?:^|\s)--test(?:\s|$)", cmd)
    }
    assert expected_scripts.issubset(node_test_scripts)

    for name, cmd in sorted(node_test_scripts.items()):
        timeout_ms = _extract_node_test_timeout_ms(cmd)
        assert timeout_ms is not None, (
            f"gui/next/package.json script {name!r} runs `node --test` without "
            f"--test-timeout: {cmd!r}"
        )
        assert 0 < timeout_ms <= MAX_NODE_TEST_TIMEOUT_MS, (
            f"gui/next/package.json script {name!r} timeout {timeout_ms}ms must be "
            f"within (0, {MAX_NODE_TEST_TIMEOUT_MS}]"
        )


def test_2762_gui_ci_workflow_bounds_next_browser_test_timeout() -> None:
    workflow = yaml.safe_load(GUI_CI_WORKFLOW.read_text(encoding="utf-8"))
    jobs: dict[str, dict[str, object]] = workflow["jobs"]
    assert "next-browser" in jobs
    assert "next-browser-daemon" in jobs

    invocations: list[tuple[str, str, str]] = []
    for job_name, job in jobs.items():
        steps = job.get("steps")
        if not isinstance(steps, list):
            continue
        for step in steps:
            if not isinstance(step, dict):
                continue
            run_script = step.get("run")
            if not isinstance(run_script, str):
                continue
            step_name = str(step.get("name", "<unnamed>"))
            for line in run_script.splitlines():
                stripped = line.strip()
                if stripped.startswith("#"):
                    continue
                if "node " in stripped and re.search(
                    r"(?:^|\s)--test(?:\s|$)", stripped
                ):
                    invocations.append((job_name, step_name, stripped))

    seen_jobs = {job_name for job_name, _, _ in invocations}
    assert {"next-browser", "next-browser-daemon"}.issubset(seen_jobs)

    for job_name, step_name, command in invocations:
        timeout_ms = _extract_node_test_timeout_ms(command)
        assert timeout_ms is not None, (
            f".github/workflows/gui-ci.yml {job_name}/{step_name} runs `node --test` "
            f"without --test-timeout: {command!r}"
        )
        assert 0 < timeout_ms <= MAX_NODE_TEST_TIMEOUT_MS, (
            f".github/workflows/gui-ci.yml {job_name}/{step_name} timeout "
            f"{timeout_ms}ms must be within (0, {MAX_NODE_TEST_TIMEOUT_MS}]"
        )


def test_2762_pyproject_configures_pytest_faulthandler_timeout() -> None:
    pyproject = tomllib.loads(PYPROJECT_TOML.read_text(encoding="utf-8"))
    ini = pyproject["tool"]["pytest"]["ini_options"]
    faulthandler_timeout = ini.get("faulthandler_timeout")
    assert isinstance(faulthandler_timeout, int | float), (
        "pyproject.toml [tool.pytest.ini_options] must set faulthandler_timeout"
    )
    assert 0 < faulthandler_timeout <= MAX_FAULTHANDLER_TIMEOUT_S

    markers = ini.get("markers", [])
    assert any(
        isinstance(marker, str) and marker.startswith("timeout:") for marker in markers
    ), "pyproject.toml [tool.pytest.ini_options].markers must declare 'timeout:'"


def test_2762_pytest_cli_timeout_terminates_hung_test(tmp_path: Path) -> None:
    test_file = tmp_path / "test_hung_cli_timeout.py"
    test_file.write_text(
        "import time\n"
        "\n"
        "def test_hangs() -> None:\n"
        "    time.sleep(30)\n"
        "\n"
        "def test_after_hang_still_runs() -> None:\n"
        "    assert True\n",
        encoding="utf-8",
    )
    result, elapsed = _run_pytest_with_conftest(test_file, "--test-timeout=0.5")
    combined = result.stdout + "\n" + result.stderr
    assert elapsed < 10.0, f"hung test was not terminated promptly ({elapsed:.2f}s)"
    assert result.returncode == 1, combined
    assert "timed out" in combined.lower(), combined
    assert "1 failed, 1 passed" in result.stdout, combined
    assert "Current thread" in result.stderr or "Thread 0x" in result.stderr, (
        f"expected faulthandler traceback on stderr, got:\n{result.stderr}"
    )


def test_2762_pytest_timeout_marker_and_disable(tmp_path: Path) -> None:
    test_file = tmp_path / "test_marker_timeout.py"
    test_file.write_text(
        "import time\n"
        "import pytest\n"
        "\n"
        "@pytest.mark.timeout(0.5)\n"
        "def test_marker_hangs() -> None:\n"
        "    time.sleep(30)\n"
        "\n"
        "@pytest.mark.timeout(0)\n"
        "def test_marker_disabled() -> None:\n"
        "    time.sleep(0.05)\n",
        encoding="utf-8",
    )
    result, elapsed = _run_pytest_with_conftest(test_file)
    combined = result.stdout + "\n" + result.stderr
    assert elapsed < 10.0, (
        f"marked hung test did not terminate promptly ({elapsed:.2f}s)"
    )
    assert result.returncode == 1, combined
    assert "timed out" in combined.lower(), combined
    assert "1 failed, 1 passed" in result.stdout, combined

    fast_file = tmp_path / "test_disable_cli_timeout.py"
    fast_file.write_text(
        "import time\n\ndef test_quick() -> None:\n    time.sleep(0.05)\n",
        encoding="utf-8",
    )
    disabled_result, _ = _run_pytest_with_conftest(fast_file, "--test-timeout=0")
    assert disabled_result.returncode == 0, (
        disabled_result.stdout + disabled_result.stderr
    )


def test_2762_timer_fallback_interrupts_hung_code() -> None:
    from tests.timeout_guard import (
        TestTimeoutError,
        enforce_test_timeout,
        parse_test_timeout,
    )

    assert parse_test_timeout("0") == 0.0
    assert parse_test_timeout("420") == 420.0
    assert parse_test_timeout("1.5") == 1.5
    for bad in ("-1", "nan", "inf", "-inf", "abc"):
        with pytest.raises(ValueError):
            parse_test_timeout(bad)

    start = time.monotonic()
    with pytest.raises(TestTimeoutError, match="timed out"):
        with enforce_test_timeout(
            0.3,
            phase="call",
            nodeid="tests/test_ci_test_timeouts.py::fallback",
            use_signal=False,
            hard_exit_grace=0.0,
        ):
            while True:
                time.sleep(0.02)
    assert time.monotonic() - start < 5.0

"""Exercise the CI Pixi installer without downloads or backoff delays."""

import os
import subprocess
from pathlib import Path
from queue import Queue
from threading import Thread

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
ACTION = ROOT / ".github/actions/setup-pixi"
pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX stand-in executables")


@pytest.fixture
def installer(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pixi = bin_dir / "pixi"
    pixi.write_text(
        """#!/usr/bin/env bash
set -eu
attempt=1
if [ -f attempts ]; then attempt=$(($(cat attempts) + 1)); fi
printf '%s\n' "$attempt" > attempts
printf '%s\n' "$*" >> arguments
printf 'attempt %s stdout\n' "$attempt"
printf 'attempt %s stderr\n' "$attempt" >&2
if [ "${STREAM_TEST:-false}" = true ]; then read -r reply; fi
if [ "$attempt" -le "$FAILURES" ]; then
  printf '%s\n' "$ERROR" >&2
  exit "$FAILURE_CODE"
fi
printf 'installed\n'
""",
        encoding="utf-8",
    )
    pixi.chmod(0o755)
    sleep = bin_dir / "sleep"
    sleep.write_text('#!/bin/sh\nprintf "%s\\n" "$1" >> delays\n', encoding="utf-8")
    sleep.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "GITHUB_ACTION_PATH": str(ACTION),
        "ENVIRONMENTS": "default",
        "LOCKED": "true",
        "FAILURES": "1",
        "FAILURE_CODE": "37",
        "ERROR": "http2 error: refused stream before processing any application logic",
        "TMPDIR": str(tmp_path),
    }
    return tmp_path, env


def install_command() -> list[str]:
    action = yaml.safe_load((ACTION / "action.yml").read_text(encoding="utf-8"))
    step = next(
        step
        for step in action["runs"]["steps"]
        if step["name"] == "Install selected environments"
    )
    return ["bash", "-euo", "pipefail", "-c", step["run"]]


def run_installer(
    installer: tuple[Path, dict[str, str]],
) -> subprocess.CompletedProcess[str]:
    cwd, env = installer
    return subprocess.run(
        install_command(),
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
        timeout=10,
    )


def test_pixi_install_refused_stream_then_success(
    installer: tuple[Path, dict[str, str]],
) -> None:
    cwd, _ = installer
    result = run_installer(installer)
    assert result.returncode == 0, result.stdout
    assert (cwd / "attempts").read_text() == "2\n"
    assert (cwd / "delays").read_text() == "10\n"
    assert result.stdout.count("::warning::") == 1
    assert "Retrying pixi install" in result.stdout
    assert "installed" in result.stdout
    assert list(cwd.glob("pixi-install.*")) == []


def test_pixi_install_exhausted_network_retries_preserve_exit_code(
    installer: tuple[Path, dict[str, str]],
) -> None:
    cwd, env = installer
    env["FAILURES"] = "3"
    result = run_installer(installer)
    assert result.returncode == 37
    assert (cwd / "attempts").read_text() == "3\n"
    assert (cwd / "delays").read_text() == "10\n30\n"
    assert result.stdout.count(env["ERROR"]) == 3
    assert result.stdout.count("::warning::") == 2
    assert "installed" not in result.stdout
    assert list(cwd.glob("pixi-install.*")) == []


@pytest.mark.parametrize(
    "error",
    [
        "hash mismatch",
        "SHA-256 mismatch; earlier download timed out",
        "checksum mismatch; http2 error",
        "lock file is out of date",
        "lock file not up-to-date; connection reset",
        "unsatisfiable dependencies; HTTP 503",
        "Cannot solve the request: No solution found",
        "HTTP status client error (404 Not Found)",
        "HTTP 404; connection reset",
        "No space left on device; connection reset",
        "disk full; timeout",
        "unknown install error",
        "failed to install package-500.conda",
        "HTTP error downloading package-500.conda",
        "HTTP 501 Not Implemented",
        "HTTP 403 Forbidden",
    ],
)
def test_pixi_install_permanent_error_is_not_retried(
    installer: tuple[Path, dict[str, str]], error: str
) -> None:
    cwd, env = installer
    env["ERROR"] = error
    env["ENVIRONMENTS"] = "default dev"
    result = run_installer(installer)
    assert result.returncode == 37
    assert (cwd / "attempts").read_text() == "1\n"
    assert not (cwd / "delays").exists()
    assert result.stdout.count(error) == 1
    assert "::warning::" not in result.stdout


@pytest.mark.parametrize(
    "error",
    [
        "refused stream",
        "stream reset by peer",
        "reset stream",
        "http2 error",
        "connection reset by peer",
        "connection closed before message completed",
        "operation timed out",
        "request timeout",
        "dns error: failed to lookup address information",
        "Temporary failure in name resolution",
        "Could not resolve host: example.invalid",
        "HTTP 503 Service Unavailable",
        "HTTP/1.1 502 Bad Gateway",
        "HTTP error: 429 Too Many Requests",
        "HTTP status code: 408",
        *[
            f"HTTP status server error ({code})"
            for code in (408, 429, 500, 502, 503, 504)
        ],
    ],
)
def test_pixi_install_transient_errors_are_retried(
    installer: tuple[Path, dict[str, str]], error: str
) -> None:
    cwd, env = installer
    env["ERROR"] = error
    result = run_installer(installer)
    assert result.returncode == 0, result.stdout
    assert (cwd / "attempts").read_text() == "2\n"


def test_pixi_install_output_order_and_environment_flags(
    installer: tuple[Path, dict[str, str]],
) -> None:
    cwd, env = installer
    env["ENVIRONMENTS"] = "default dev"
    result = run_installer(installer)
    assert result.returncode == 0, result.stdout
    lines = result.stdout.splitlines()
    positions = [
        lines.index(line)
        for line in (
            "attempt 1 stdout",
            "attempt 1 stderr",
            env["ERROR"],
            "attempt 2 stdout",
            "attempt 2 stderr",
            "installed",
            "attempt 3 stdout",
            "attempt 3 stderr",
        )
    ]
    assert positions == sorted(positions)
    for attempt in (1, 2, 3):
        assert lines.count(f"attempt {attempt} stdout") == 1
        assert lines.count(f"attempt {attempt} stderr") == 1
    warning = next(i for i, line in enumerate(lines) if line.startswith("::warning::"))
    assert positions[2] < warning < positions[3]
    # contract: preserve the action's environment selection and locked flag on every attempt.
    assert (cwd / "arguments").read_text().splitlines() == [
        "install -e default --locked",
        "install -e default --locked",
        "install -e dev --locked",
    ]


def test_pixi_install_unlocked_success_never_retries(
    installer: tuple[Path, dict[str, str]],
) -> None:
    cwd, env = installer
    env.update(LOCKED="false", FAILURES="0")
    result = run_installer(installer)
    assert result.returncode == 0, result.stdout
    assert (cwd / "arguments").read_text() == "install -e default\n"
    assert not (cwd / "delays").exists()


def test_pixi_install_streams_before_process_exits(
    installer: tuple[Path, dict[str, str]],
) -> None:
    cwd, env = installer
    env.update(STREAM_TEST="true", FAILURES="0")
    with subprocess.Popen(
        install_command(),
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    ) as process:
        assert process.stdout is not None
        assert process.stdin is not None
        output: Queue[str] = Queue()

        def read_output() -> None:
            assert process.stdout is not None
            for line in process.stdout:
                output.put(line)
            output.put("EOF")

        reader = Thread(target=read_output, daemon=True)
        reader.start()
        try:
            while True:
                line = output.get(timeout=10)
                assert line != "EOF", "installer exited without streaming output"
                if line == "attempt 1 stderr\n":
                    break
            # The stand-in cannot finish until the live output has reached us.
            assert process.poll() is None
            process.stdin.write("continue\n")
            process.stdin.flush()
            assert process.wait(timeout=10) == 0
        finally:
            process.stdin.close()
            if process.poll() is None:
                process.kill()
            reader.join(timeout=10)


def test_pixi_install_action_only_saves_cache_after_success() -> None:
    action = yaml.safe_load((ACTION / "action.yml").read_text(encoding="utf-8"))
    steps = action["runs"]["steps"]
    install = next(
        step for step in steps if step["name"] == "Install selected environments"
    )
    assert 'bash "$GITHUB_ACTION_PATH/pixi-install.sh"' in install["run"]
    assert not install.get("continue-on-error", False)
    save = next(
        step
        for step in steps
        if step["name"] == "Seed the shared environment from main only"
    )
    assert steps.index(save) > steps.index(install)
    assert "always(" not in save["if"]
    assert "failure(" not in save["if"]
    assert "cancelled(" not in save["if"]

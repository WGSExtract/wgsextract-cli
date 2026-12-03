"""The CLI's output is UTF-8 even when the platform's default isn't."""

import os
import subprocess
import sys
from pathlib import Path


def test_1506_version_ignores_a_closed_output_pipe(tmp_path: Path) -> None:
    config = tmp_path / "empty.toml"
    config.touch()
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    try:
        run = subprocess.run(
            [
                sys.executable,
                "-u",
                "-m",
                "wgsextract_cli",
                "--config",
                str(config),
                "--version",
            ],
            stdout=write_fd,
            stderr=subprocess.PIPE,
            timeout=8,
        )
    finally:
        os.close(write_fd)
    assert run.returncode == 0
    assert run.stderr == b""


def test_piped_output_becomes_utf8() -> None:
    # Piped stdout on Windows uses the ANSI code page, which has no emoji.
    script = r"""
from wgsextract_cli.cli.stdio import configure_stdio_encoding

configure_stdio_encoding()
print("\u2139\ufe0f: done")
"""
    run = subprocess.run(
        [sys.executable, "-c", script],
        env=dict(os.environ, PYTHONIOENCODING="cp1252"),
        capture_output=True,
        check=True,
    )
    assert run.stdout == f"ℹ️: done{os.linesep}".encode()


def test_1926_tool_pipes_decode_utf8_under_a_non_utf8_locale() -> None:
    script = r"""
import subprocess
import sys

from wgsextract_cli.core.utils import popen, run_command

command = [sys.executable, "-c", r"import sys; sys.stdout.buffer.write(b'caf\xc3\xa9\n')"]
assert run_command(command, capture_output=True).stdout == "caf\u00e9\n"
with popen(command, stdout=subprocess.PIPE, text=True) as process:
    assert process.communicate(timeout=10)[0] == "caf\u00e9\n"
    assert process.returncode == 0
"""
    run = subprocess.run(
        [sys.executable, "-X", "utf8=0", "-c", script],
        env=dict(os.environ, LC_ALL="C", PYTHONCOERCECLOCALE="0"),
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )
    assert run.returncode == 0, run.stderr

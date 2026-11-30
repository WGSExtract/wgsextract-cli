"""Checked Git reads for maintainer scripts; callers own output parsing."""

from __future__ import annotations

import subprocess
from pathlib import Path


def git_bytes(
    *args: str,
    cwd: Path | None = None,
    stderr: int | None = None,
    timeout: float | None = None,
) -> bytes:
    return subprocess.check_output(
        ["git", *args], cwd=cwd, stderr=stderr, timeout=timeout
    )


def git_text(
    *args: str,
    cwd: Path | None = None,
    stderr: int | None = None,
    encoding: str | None = None,
    errors: str | None = None,
) -> str:
    return subprocess.check_output(
        ["git", *args],
        cwd=cwd,
        stderr=stderr,
        text=True,
        encoding=encoding,
        errors=errors,
    )

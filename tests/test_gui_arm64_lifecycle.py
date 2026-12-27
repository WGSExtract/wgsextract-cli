"""The native ARM64 installer run accepts only the CLI's own refusal (#2951)."""

import json
import subprocess
from pathlib import Path

import pytest

from wgsextract_cli.core.runtime_discovery import runtime_on_path

ROOT = Path(__file__).resolve().parents[1]
CHECKS = ROOT / "gui/scripts/windows-arm64-lifecycle.ps1"
REFUSAL = next(
    line.split("echo ", 1)[1].replace("^", "")
    for line in (ROOT / "install_windows.bat").read_text(encoding="utf-8").splitlines()
    if "win-arm64" in line and "echo " in line
)
PIXI_OK = {"id": "pixi", "status": "ok"}
CLI_FAILED = {"id": "install-wgsextract-windows", "status": "failed"}


@pytest.mark.parametrize(
    ("status", "results", "output", "error"),
    [
        ("failed", [PIXI_OK, CLI_FAILED], REFUSAL, ""),
        ("ok", [PIXI_OK, {**CLI_FAILED, "status": "ok"}], REFUSAL, "status=ok"),
        ("failed", [{**PIXI_OK, "status": "failed"}], REFUSAL, "failed=pixi"),
        ("failed", [], "Not enough disk space", "status=failed failed="),
        ("failed", [PIXI_OK, CLI_FAILED], "HTTP 504", "without saying"),
    ],
    ids=["refused", "installed", "other-step", "precheck", "other-failure"],
)
def test_2951_only_the_cli_refusal_passes(
    status: str, results: list[dict[str, str]], output: str, error: str
) -> None:
    shell = runtime_on_path("pwsh")
    if shell is None:
        pytest.skip("The lifecycle checks run in PowerShell 7")
    summary = json.dumps({"status": status, "results": results})
    run = subprocess.run(
        [
            shell,
            "-NoProfile",
            "-Command",
            "$ErrorActionPreference = 'Stop'; Set-StrictMode -Version 2.0; "
            f". '{CHECKS}'; "
            f"try {{ Assert-CliSetupRefused ('{summary}' | ConvertFrom-Json) '{output}' }} "
            "catch { [Console]::Error.WriteLine($_.Exception.Message); exit 1 }",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert run.returncode == (1 if error else 0), run.stdout + run.stderr
    assert error in run.stderr

"""Windows desktop entry points preserve CLI arguments and explicit exit codes."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "gui/examples/WGSExtract/scripts/windows"
pytestmark = pytest.mark.skipif(
    os.name != "nt", reason="Windows PowerShell entry points"
)


def _run(script, *args, env=None):
    return subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            *args,
        ],
        env={**os.environ, **(env or {})},
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_environment_wrapper_usage_exit_code():
    result = _run(SCRIPTS / "run-wgsextract-env.ps1")
    assert result.returncode == 64, result.stderr
    assert "Usage:" in result.stderr


def test_environment_wrapper_invalid_pixi_exit_code(tmp_path):
    app = tmp_path / "runtime" / "app"
    prefix = app / ".pixi" / "envs" / "default" / "conda-meta"
    prefix.mkdir(parents=True)
    (prefix / "pixi").touch()
    bindir = app.parent / "bin"
    bindir.mkdir()
    (bindir / "wgsextract.cmd").touch()
    result = _run(
        SCRIPTS / "run-wgsextract-env.ps1",
        "wgsextract",
        env={
            "WGSEXTRACT_APP_DIR": str(app),
            "PIXI": str(tmp_path / "missing.exe"),
        },
    )
    assert result.returncode == 127, result.stderr
    assert "PIXI is set" in result.stderr


def test_cli_wrapper_forwards_empty_equals_input(tmp_path):
    script = tmp_path / "run-wgsextract.ps1"
    shutil.copy2(SCRIPTS / script.name, script)
    record = tmp_path / "args.json"
    (tmp_path / "run-wgsextract-env.ps1").write_text(
        "$args | ConvertTo-Json | Set-Content -LiteralPath $env:WGSE_TEST_ARGS\nexit 0\n"
    )
    result = _run(script, "inspect", "--input=", env={"WGSE_TEST_ARGS": str(record)})
    assert result.returncode == 0, result.stderr
    assert "--input=" in json.loads(record.read_text(encoding="utf-8-sig"))

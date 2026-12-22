"""Windows settings bootstrap must preserve non-ASCII workspace paths on stdout."""

import codecs
import json
import os
import subprocess
import tomllib
from pathlib import Path

import pytest

from wgsextract_cli.core.runtime_discovery import find_runtime

ROOT = Path(__file__).resolve().parents[1]
POWERSHELL = find_runtime("powershell.exe") or find_runtime("pwsh")
SCRIPT = (
    ROOT / "gui/examples/WGSExtract/scripts/windows/bootstrap-wgsextract-config.ps1"
)


@pytest.mark.skipif(POWERSHELL is None, reason="PowerShell is not installed")
@pytest.mark.parametrize("legacy_code_page", [False, True])
def test_windows_config_bootstrap_emits_utf8_paths(
    tmp_path: Path, legacy_code_page: bool
) -> None:
    users = tmp_path / "Zoë-東京" / "wgs-extract"
    bundle = tmp_path / "app-Élodie"
    config = users / "config.toml"
    script = SCRIPT
    arguments: list[str] = []
    if legacy_code_page:
        # Reproduce Windows PowerShell's non-UTF-8 console on PowerShell Core too.
        script = tmp_path / "legacy-console.ps1"
        script.write_text(
            "[Console]::OutputEncoding = [Text.Encoding]::GetEncoding(437)\n"
            "& $args[0]\n",
            encoding="ascii",
        )
        arguments.append(str(SCRIPT))
    result = subprocess.run(
        [
            str(POWERSHELL),
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            *arguments,
        ],
        env={
            **os.environ,
            "WGSEXTRACT_GUI_USERS_WORKSPACE": str(users),
            "WGSEXTRACT_GUI_BUNDLE_WORKSPACE": str(bundle),
            "WGSEXTRACT_GUI_CONFIG_PATH": str(config),
            "WGSEXTRACT_GUI_CLI_INSTALL": "bundled",
        },
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert not result.stdout.startswith(codecs.BOM_UTF8)
    generated = json.loads(result.stdout.decode("utf-8"))
    assert generated["path"] == str(config)
    settings = tomllib.loads(generated["contents"])
    assert settings["reference_library"] == str(users / "reference")
    assert settings["temp_directory"] == str(users / "temp")
    assert settings["log_dir"] == str(bundle / "logs")
    assert (users / "temp").is_dir()
    assert (bundle / "logs").is_dir()

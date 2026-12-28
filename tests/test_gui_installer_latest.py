"""Desktop runtime setup selects a published CLI, never a data release."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.installer_release_helpers import releases_list
from wgsextract_cli.core.runtime_discovery import runtime_on_path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "gui/examples/WGSExtract/scripts"
SH = shutil.which("sh")
POWERSHELL = runtime_on_path("pwsh", "powershell.exe")


@pytest.mark.skipif(not SH or os.name == "nt", reason="POSIX shell required")
@pytest.mark.parametrize("list_result", ["releases", "failure"])
def test_2850_gui_posix_latest_ignores_data_release(
    tmp_path: Path, list_result: str
) -> None:
    payload = tmp_path / "releases.json"
    payload.write_text(json.dumps(releases_list()), encoding="utf-8")
    curl = tmp_path / "curl"
    curl.write_text(
        '#!/bin/sh\nfor url do :; done\ncase "$url" in\n'
        '  */releases/latest) echo "https://github.com/WGSExtract/wgsextract-cli/releases/tag/reference-bootstrap-v1.0.3";;\n'
        '  "https://api.github.com/repos/WGSExtract/wgsextract-cli/releases?per_page=100") '
        + (f"cat '{payload}'" if list_result == "releases" else "exit 22")
        + ';;\n  *) echo "unexpected URL: $url" >&2; exit 99;;\nesac\n',
        encoding="utf-8",
    )
    curl.chmod(0o755)
    source = (SCRIPTS / "posix/setup-wgsextract-pixi.sh").read_text()
    functions = source[
        source.index("log() {") : source.index("command_exists curl || fail")
    ]
    result = subprocess.run(
        [
            str(SH),
            "-c",
            "set -eu\n" + functions + "\nresolve_archive_urls\nprintf '%s\\n' \"$REF\"",
        ],
        env={
            **{k: v for k, v in os.environ.items() if not k.startswith("WGSEXTRACT_")},
            "PATH": str(tmp_path) + os.pathsep + os.environ.get("PATH", os.defpath),
            "REPO_URL": "https://github.com/WGSExtract/wgsextract-cli",
            "REQUESTED_REF": "latest",
        },
        capture_output=True,
        text=True,
        timeout=20,
    )
    if list_result == "releases":
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "v0.18.0"
    else:
        assert result.returncode != 0
        assert "Could not determine latest release tag" in result.stderr
        assert "WGSEXTRACT_RELEASE_TAG" in result.stderr


@pytest.mark.skipif(not POWERSHELL, reason="PowerShell required")
@pytest.mark.parametrize(
    ("line_ending", "list_result"),
    [
        # Source normalization precedes either release-list outcome.
        pytest.param("\n", "releases", id="lf-releases"),
        pytest.param("\r\n", "failure", id="crlf-failure"),
    ],
)
def test_2850_gui_windows_latest_ignores_data_release(
    tmp_path: Path, list_result: str, line_ending: str
) -> None:
    payload = tmp_path / "releases.json"
    payload.write_text(json.dumps(releases_list()), encoding="utf-8")
    script = tmp_path / "latest.ps1"
    setup = tmp_path / "setup.ps1"
    setup.write_text(
        (SCRIPTS / "windows/setup-wgsextract-pixi.ps1").read_text(),
        encoding="utf-8",
        newline=line_ending,
    )
    failure = (
        "throw 'API unavailable'"
        if list_result == "failure"
        else f"return Get-Content -Raw '{payload}'"
    )
    script.write_text(
        "$ErrorActionPreference = 'Stop'\n"
        + f'$source = (Get-Content -Raw \'{setup}\').Replace("`r`n", "`n")\n'
        + "$ast = [System.Management.Automation.Language.Parser]::ParseInput($source, [ref]$null, [ref]$null)\n"
        + "$ast.EndBlock.Statements | Where-Object { $_ -is [System.Management.Automation.Language.FunctionDefinitionAst] } | ForEach-Object { Invoke-Expression $_.Extent.Text }\n"
        + "function Request([hashtable]$Options) {\n"
        + "  if ($Options.Method -eq 'HEAD') { return [uri]'https://github.com/WGSExtract/wgsextract-cli/releases/tag/reference-bootstrap-v1.0.3' }\n"
        + "  if ($Options.Uri -ne 'https://api.github.com/repos/WGSExtract/wgsextract-cli/releases?per_page=100') { throw 'Unexpected API URL' }\n"
        + "  "
        + failure
        + "\n}\n"
        + "function Invoke-WebRequest { return @{ Headers = @{Location = 'https://github.com/WGSExtract/wgsextract-cli/releases/tag/reference-bootstrap-v1.0.3'} } }\n"
        + "$requestedRef = 'latest'; $repoUrl = 'https://github.com/WGSExtract/wgsextract-cli'\n"
        + "$env:WGSEXTRACT_ARCHIVE_URL = ''; $env:WGSEXTRACT_REF = ''; $env:WGSEXTRACT_RELEASE_TAG = ''\n"
        + "$start = $source.IndexOf('$ref = $requestedRef' + \"`n\")\n"
        + "$end = $source.IndexOf('New-Item -ItemType Directory -Force -Path $installDir')\n"
        + "Invoke-Expression $source.Substring($start, $end - $start)\nWrite-Output $ref\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [str(POWERSHELL), "-NoProfile", "-NonInteractive", "-File", str(script)],
        capture_output=True,
        text=True,
        timeout=20,
    )
    if list_result == "releases":
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "v0.18.0"
    else:
        assert result.returncode != 0
        assert "Could not determine latest release tag" in result.stderr
        assert "WGSEXTRACT_RELEASE_TAG" in result.stderr

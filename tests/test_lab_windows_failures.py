"""Windows guest failures use real native exits and provider errors."""

import os
import subprocess
from pathlib import Path

import pytest

GUEST = Path(__file__).resolve().parents[1] / "scripts/installlab/guest/windows"
pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows guest checks")


def run_functions(tmp_path, source, functions, body):
    script = tmp_path / "harness.ps1"
    script.write_text(
        """param($Source, $Root)
$ErrorActionPreference = 'Stop'
$tokens = $null; $errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Source, [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw ($errors -join "`n") }
foreach ($name in @("""
        + ",".join(f"'{name}'" for name in functions)
        + """)) {
    $definition = $ast.Find({param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq $name}, $false)
    $file = Join-Path $Root "$name.ps1"
    Set-Content -LiteralPath $file -Value $definition.Extent.Text
    . $file
}
"""
        + body
    )
    return subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-File",
            str(script),
            str(GUEST / source),
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_3155_failed_native_task_launch_does_not_wait(tmp_path):
    result = run_functions(
        tmp_path,
        "gui-scenario.ps1",
        ["Invoke-InSession"],
        r"""
$R = $Root
$script:waited = $false
$script:deleted = $false
function Write-Text($Path, $Text) { Set-Content $Path $Text }
function Wait-ForFile($Path, $Seconds) { $script:waited = $true }
function schtasks.exe {
    if ($args[0] -eq '/Run') {
        & "$env:SystemRoot\System32\schtasks.exe" /Run /TN "wgse-nonexistent-med-M03"
        $global:LASTEXITCODE = $LASTEXITCODE
    } else {
        if ($args[0] -eq '/Delete') { $script:deleted = $true }
        $global:LASTEXITCODE = 0
    }
}
try { Invoke-InSession uninstall @{} 7200 } catch { $message = $_.Exception.Message }
if ($script:waited) { throw 'waited after failed native launch' }
if (-not $script:deleted) { throw 'task cleanup skipped' }
if ($message -notmatch 'could not run') { throw "wrong failure: $message" }
""",
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_3155_registry_nonmissing_provider_failure_is_recorded(tmp_path):
    result = run_functions(
        tmp_path,
        "inventory.ps1",
        ["Add-Line", "Add-RegistryValues", "Add-RegistrySubkeys"],
        r"""
$ErrorActionPreference = 'SilentlyContinue'
$lines = New-Object System.Collections.Generic.List[string]
$excludeSlash = ''
Add-RegistryValues 'HKCU:\Software\wgse-nonexistent-med-M03'
if ($lines.Count -ne 0) { throw 'missing key recorded as failure' }
Add-RegistryValues 'NoSuchRegistryDrive:\Environment'
Add-RegistrySubkeys 'NoSuchRegistryDrive:\Software'
$ErrorActionPreference = 'Stop'
if (@($lines | Where-Object { $_.StartsWith("error`t") }).Count -ne 2) { throw 'provider failures silently omitted' }
""",
    )
    assert result.returncode == 0, result.stdout + result.stderr

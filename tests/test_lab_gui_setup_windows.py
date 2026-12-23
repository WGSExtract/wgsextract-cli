"""Run the Windows setup step with deterministic desktop/process/clock boundaries."""

import json
import subprocess
from pathlib import Path

import pytest

from wgsextract_cli.core.runtime_discovery import runtime_on_path

SCENARIO = (
    Path(__file__).resolve().parents[1]
    / "scripts/installlab/guest/windows/gui-scenario.ps1"
)

# Extract executable AST nodes, not a copied implementation of the setup loop.
HARNESS = r"""
param($Scenario, $Root, $Backend, [int]$StartsAt, [int]$DiesAt)
$ErrorActionPreference = 'Stop'
$R = $Root
$Evidence = Join-Path $R 'evidence'
$AppData = Join-Path $R 'app-data'
$InstallDir = Join-Path $R 'installed'
$AppProcess = 'wgsextract-gui'
$lab = @{}
$script:Poll = 0
$script:Marks = @()
$script:Closes = @()
$script:EventsSeen = 0
$script:Now = [datetime]'2026-01-01T00:00:00Z'
New-Item -ItemType Directory -Path $Evidence -Force | Out-Null

function Write-Text($Path, $Text) { Set-Content -LiteralPath $Path -Value $Text }
function Get-Date { $script:Now }
function Add-Mark($Event) { $script:Marks += $Event }
function Get-Process { [pscustomobject]@{ ProcessName = $AppProcess; Id = 101 } }
function Get-Backend {
    if ($Backend -ne 'missing' -and $script:Poll -ge $StartsAt -and $script:Poll -lt $DiesAt) {
        [pscustomobject]@{ ProcessName = $Backend; Id = 102 }
    }
}
function Get-AppProcesses { Get-Process; Get-Backend }
function Invoke-InSession($Action, $Request, $Seconds) {
    if ($Action -ne 'launch') { throw "unexpected session action $Action" }
}
function Close-App($Reason, $Events) {
    $script:Closes += @{ reason = $Reason; events = $Events; poll = $script:Poll }
}
function Start-Sleep {
    # Advance virtual time and append real NDJSON files at poll boundaries.
    $script:Poll++
    $seconds = if ($Backend -eq 'missing') { 600 } else { 5 }
    $script:Now = $script:Now.AddSeconds($seconds)
    if ($script:Poll -gt 3) { throw 'fixture exhausted: setup did not terminate' }
    $events = Join-Path $R 'setup-events.ndjson'
    # A missing or dead backend cannot produce setup events.
    if (Get-Backend) {
        if ($script:Poll -eq ($StartsAt + 1)) {
            Set-Content -LiteralPath $events -Value '{"type":"step-start","step":{"id":"pixi"}}'
        }
        if ($script:Poll -eq ($StartsAt + 2)) {
            Add-Content -LiteralPath $events -Value '{"type":"complete","result":{"status":"ok","results":[{"id":"pixi","exitCode":0}]}}'
        }
    }
}

$tokens = $null; $errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Scenario, [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw ($errors -join "`n") }
foreach ($name in 'PsStep', 'Add-EventsMark') {
    $function = @($ast.FindAll({
        param($node)
        $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $name
    }, $false))
    if ($function.Count -ne 1) { throw "expected one $name function" }
    . ([scriptblock]::Create($function[0].Extent.Text))
}
$setup = @($ast.FindAll({
    param($node)
    $node -is [System.Management.Automation.Language.CommandAst] -and
    $node.GetCommandName() -eq 'PsStep' -and $node.CommandElements[1].Value -eq 'setup'
}, $false))
if ($setup.Count -ne 1) { throw 'expected one setup step' }
. ([scriptblock]::Create($setup[0].Extent.Text))
@{ closes = @($script:Closes); marks = @($script:Marks); polls = $script:Poll } |
    ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $R 'observed.json')
"""


@pytest.mark.parametrize(
    ("backend", "starts_at", "dies_at", "error", "polls"),
    [
        pytest.param("wgsextractd", 0, 99, "", 2, id="go-before-first-event"),
        pytest.param("node", 0, 99, "", 2, id="legacy-node-completes"),
        pytest.param("wgsextractd", 1, 99, "", 3, id="go-delayed-start"),
        pytest.param("node", 1, 99, "", 3, id="node-delayed-start"),
        pytest.param("missing", 0, 99, "20 minutes", 2, id="never-seen-times-out"),
        pytest.param(
            "wgsextractd", 0, 1, "backend", 1, id="go-dies-before-first-event"
        ),
        pytest.param("node", 0, 1, "backend", 1, id="node-dies-before-first-event"),
    ],
)
def test_2816_windows_setup_waits_for_live_backend_and_always_closes(
    tmp_path: Path,
    backend: str,
    starts_at: int,
    dies_at: int,
    error: str,
    polls: int,
) -> None:
    shell = runtime_on_path("pwsh")
    if shell is None:
        pytest.skip("Windows setup regression needs PowerShell Core")
    script = tmp_path / "setup-fixture.ps1"
    script.write_text(HARNESS, encoding="utf-8")
    run = subprocess.run(
        [
            shell,
            "-NoProfile",
            "-File",
            str(script),
            "-Scenario",
            str(SCENARIO),
            "-Root",
            str(tmp_path),
            "-Backend",
            backend,
            "-StartsAt",
            str(starts_at),
            "-DiesAt",
            str(dies_at),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    evidence = tmp_path / "evidence"
    log = (evidence / "setup.log").read_text(encoding="utf-8-sig")
    rc = (evidence / "setup.rc").read_text(encoding="utf-8-sig").strip()
    assert rc == ("1" if error else "0"), log
    observed = json.loads((tmp_path / "observed.json").read_text(encoding="utf-8-sig"))
    assert observed["polls"] == polls, log
    seconds = (evidence / "setup.seconds").read_text(encoding="utf-8-sig").strip()
    assert int(seconds) == polls * (600 if backend == "missing" else 5)
    assert len(observed["closes"]) == 1
    close = observed["closes"][0]
    assert Path(close["events"]) == tmp_path / "setup-events.ndjson"
    assert close["poll"] == polls
    result_file = tmp_path / "setup-result.json"
    if not error:
        assert json.loads(result_file.read_text(encoding="utf-8-sig")) == {
            "status": "ok",
            "results": [{"id": "pixi", "exitCode": 0}],
        }
        assert close["reason"] == "setup complete"
        assert "setup-events 1" in observed["marks"]
        assert "setup-events 2" in observed["marks"]
    else:
        assert not result_file.exists()
        assert error in close["reason"].lower(), log
        assert close["reason"] in log
        assert not (tmp_path / "setup-events.ndjson").exists()
        assert "fixture exhausted" not in log

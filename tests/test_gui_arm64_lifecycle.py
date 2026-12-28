"""The native ARM64 installer run accepts only the CLI's own refusal (#2951)."""

import json
import subprocess
from pathlib import Path

import pytest

from wgsextract_cli.core.runtime_discovery import runtime_on_path

ROOT = Path(__file__).resolve().parents[1]
LIFECYCLE = ROOT / "gui/scripts/validate-windows-tauri-lifecycle.ps1"
CHECKS = ROOT / "gui/scripts/windows-arm64-lifecycle.ps1"
REFUSAL = next(
    line.split("echo ", 1)[1].replace("^", "")
    for line in (ROOT / "install_windows.bat").read_text(encoding="utf-8").splitlines()
    if "win-arm64" in line and "echo " in line
)
PIXI_OK = {"id": "pixi", "status": "ok"}
CLI_FAILED = {"id": "install-wgsextract-windows", "status": "failed"}


def test_broker_removes_legacy_users_even_when_current_user_has_access() -> None:
    shell = runtime_on_path("pwsh")
    if shell is None:
        pytest.skip("The lifecycle checks run in PowerShell 7")
    source = LIFECYCLE.read_text(encoding="utf-8")
    grant = source[
        source.index("function Grant-ScheduledTaskRunAccess") : source.index(
            "function Ensure-WindowsAdminBroker"
        )
    ].replace(
        "[Security.Principal.WindowsIdentity]::GetCurrent().User.Value", "'S-1-5-21-42'"
    )
    fake_service = """
    $ErrorActionPreference = 'Stop'
    class TestTask {
        [string]$descriptor = 'D:(A;;GRGX;;;BU)(A;;GRGX;;;S-1-5-21-42)S:'
        [void] Connect() {}
        [TestTask] GetFolder($path) { return $this }
        [TestTask] GetTask($name) { return $this }
        [string] GetSecurityDescriptor($flags) { return $this.descriptor }
        [void] SetSecurityDescriptor($sddl, $flags) { $this.descriptor = $sddl }
    }
    $serviceStub = [TestTask]::new()
    function New-Object { return $serviceStub }
    """
    command = (
        fake_service
        + grant
        + "Grant-ScheduledTaskRunAccess test; $serviceStub.descriptor"
    )
    run = subprocess.run(
        [shell, "-NoProfile", "-Command", command],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert run.stdout.strip() == "D:(A;;GRGX;;;S-1-5-21-42)S:"


_REFUSAL_CASES = {
    "refused": ("failed", [PIXI_OK, CLI_FAILED], REFUSAL, ""),
    "installed": (
        "ok",
        [PIXI_OK, {**CLI_FAILED, "status": "ok"}],
        REFUSAL,
        "status=ok",
    ),
    "other-step": ("failed", [{**PIXI_OK, "status": "failed"}], REFUSAL, "failed=pixi"),
    "precheck": ("failed", [], "Not enough disk space", "status=failed failed="),
    "other-failure": ("failed", [PIXI_OK, CLI_FAILED], "HTTP 504", "without saying"),
}


@pytest.fixture(scope="module")
def refusal_outcomes(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    shell = runtime_on_path("pwsh")
    if shell is None:
        pytest.skip("The lifecycle checks run in PowerShell 7")
    folder = tmp_path_factory.mktemp("arm64-refusals")
    cases = folder / "cases.json"
    cases.write_text(
        json.dumps(
            [
                {
                    "name": name,
                    "summary": {"status": status, "results": results},
                    "output": output,
                }
                for name, (status, results, output, _) in _REFUSAL_CASES.items()
            ]
        ),
        encoding="utf-8",
    )
    script = folder / "check.ps1"
    script.write_text(
        "param($Checks, $Cases)\n"
        "$ErrorActionPreference = 'Stop'; Set-StrictMode -Version 2.0\n"
        ". $Checks\n"
        "$outcomes = @{}\n"
        "foreach ($case in (Get-Content -LiteralPath $Cases -Raw | ConvertFrom-Json)) {\n"
        "  try { Assert-CliSetupRefused $case.summary $case.output; $outcomes[$case.name] = '' }\n"
        "  catch { $outcomes[$case.name] = $_.Exception.Message }\n"
        "}\n"
        "$outcomes | ConvertTo-Json -Compress\n",
        encoding="utf-8",
    )
    run = subprocess.run(
        [shell, "-NoProfile", "-File", str(script), str(CHECKS), str(cases)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    decoded: dict[str, str] = json.loads(run.stdout)
    return decoded


@pytest.mark.parametrize("case", _REFUSAL_CASES)
def test_2951_only_the_cli_refusal_passes(
    refusal_outcomes: dict[str, str], case: str
) -> None:
    error = _REFUSAL_CASES[case][-1]
    observed = refusal_outcomes[case]
    assert bool(observed) is bool(error), observed
    assert error in observed


@pytest.mark.parametrize("switch", [None, "-ExpectCliRefused", "-NativeArm64"])
def test_2951_installer_only_run_rejects_the_checks_it_would_skip(
    tmp_path: Path, switch: str | None
) -> None:
    shell = runtime_on_path("pwsh")
    if shell is None:
        pytest.skip("The lifecycle checks run in PowerShell 7")
    # Only the switches and their guards: the rest changes this user's install.
    source = LIFECYCLE.read_text(encoding="utf-8")
    parameters = source[: source.index("$ErrorActionPreference")]
    guards = source[
        source.index("if ($ReplaceCurrentUserInstall -and") : source.index(
            "$appState = $null"
        )
    ]
    script = tmp_path / LIFECYCLE.name
    script.write_text(
        f"{parameters}\n$ErrorActionPreference = 'Stop'\n"
        f"function Write-Summary {{}}\n{guards}",
        encoding="utf-8",
    )
    (tmp_path / "windows-legacy-uninstall-residue.ps1").write_text(
        "function Invoke-LegacyUninstallResidue { 'installer-only run' }\n",
        encoding="utf-8",
    )
    command = [shell, "-NoProfile", "-File", str(script)]
    command += ["-InstallScope", "CurrentUser", "-LegacyUninstallResidue"]
    run = subprocess.run(
        [*command, *([switch] if switch else [])],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert run.returncode == (1 if switch else 0), run.stdout + run.stderr
    assert ("installer-only run" in run.stdout) is (switch is None)
    assert not switch or switch in run.stderr

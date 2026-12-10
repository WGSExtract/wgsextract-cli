"""Regressions for the persistent PowerShell test host."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from tests.powershell_helpers import run_powershell_file

POWERSHELL = shutil.which("pwsh") or shutil.which("powershell.exe")
pytestmark = pytest.mark.skipif(not POWERSHELL, reason="PowerShell is unavailable")


def test_persistent_host_captures_direct_console_writes_without_desync(
    tmp_path: Path,
) -> None:
    console_script = tmp_path / "console_writer.ps1"
    console_script.write_text(
        "[Console]::WriteLine('direct-console-stdout')\n"
        '[Console]::WriteLine(\'{"returncode":99,"stdout":"spoofed"}\')\n'
        "[Console]::Error.WriteLine('direct-console-stderr')\n"
        "Write-Output 'pipeline-stdout'\n",
        encoding="utf-8",
    )
    followup_script = tmp_path / "followup.ps1"
    followup_script.write_text("Write-Output 'second-call-ok'\n", encoding="utf-8")

    first = run_powershell_file(str(POWERSHELL), console_script, check=True)
    second = run_powershell_file(str(POWERSHELL), followup_script, check=True)

    assert "direct-console-stdout" in first.stdout
    assert '{"returncode":99,"stdout":"spoofed"}' in first.stdout
    assert "pipeline-stdout" in first.stdout
    assert "direct-console-stderr" in first.stderr
    assert second.stdout.strip() == "second-call-ok"
    assert second.stderr == ""


def test_persistent_host_framing_survives_raw_stdout_writes(tmp_path: Path) -> None:
    raw_script = tmp_path / "raw_stdout.ps1"
    raw_script.write_text(
        "$stream = [Console]::OpenStandardOutput()\n"
        '$bytes = [System.Text.Encoding]::UTF8.GetBytes("raw-line`nraw-no-newline")\n'
        "$stream.Write($bytes, 0, $bytes.Length)\n"
        "$stream.Flush()\n"
        "Write-Output 'after-raw'\n",
        encoding="utf-8",
    )
    followup_script = tmp_path / "after_raw_followup.ps1"
    followup_script.write_text("Write-Output 'still-in-sync'\n", encoding="utf-8")

    first = run_powershell_file(str(POWERSHELL), raw_script, check=True)
    second = run_powershell_file(str(POWERSHELL), followup_script, check=True)

    assert "raw-line" in first.stdout
    assert "raw-no-newline" in first.stdout
    assert "after-raw" in first.stdout
    assert second.stdout.strip() == "still-in-sync"


def _run_env_probe(tmp_path: Path) -> dict[str, str | None]:
    probe = tmp_path / "env_probe.ps1"
    probe.write_text(
        "$snapshot = [ordered]@{\n"
        "    env_home = $env:HOME\n"
        "    ps_home = $HOME\n"
        "    tilde_home = (Resolve-Path '~').Path\n"
        "    userprofile = $env:USERPROFILE\n"
        "    xdg_config = $env:XDG_CONFIG_HOME\n"
        "    xdg_data = $env:XDG_DATA_HOME\n"
        "    win_local = $env:WIN_PD_OVERRIDE_LOCAL_APPDATA\n"
        "    case_tag = $env:WGSE_PS_CASE_TAG\n"
        "    other_case_only = $env:WGSE_PS_OTHER_ONLY\n"
        "    leaked_script_var = $env:WGSE_PS_SCRIPT_MUTATED\n"
        "}\n"
        "$env:WGSE_PS_SCRIPT_MUTATED = 'dirty'\n"
        "Write-Output ($snapshot | ConvertTo-Json -Compress)\n",
        encoding="utf-8",
    )
    result = run_powershell_file(str(POWERSHELL), probe, check=True)
    data: dict[str, str | None] = json.loads(result.stdout.strip())
    return data


@pytest.mark.parametrize("case", ["first", "second"])
def test_persistent_host_isolates_per_test_conftest_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    monkeypatch.setenv("WGSE_PS_CASE_TAG", case)
    if case == "first":
        monkeypatch.setenv("WGSE_PS_OTHER_ONLY", "from-first")
    else:
        monkeypatch.delenv("WGSE_PS_OTHER_ONLY", raising=False)

    data = _run_env_probe(tmp_path)

    assert data["env_home"] == os.environ["HOME"]
    assert data["userprofile"] == os.environ["USERPROFILE"]
    assert data["xdg_config"] == os.environ["XDG_CONFIG_HOME"]
    assert data["xdg_data"] == os.environ["XDG_DATA_HOME"]
    assert data["win_local"] == os.environ["WIN_PD_OVERRIDE_LOCAL_APPDATA"]
    expected_ps_home = (
        os.environ["USERPROFILE"] if os.name == "nt" else os.environ["HOME"]
    )
    assert data["ps_home"] == expected_ps_home
    assert data["tilde_home"] is not None
    assert Path(data["tilde_home"]).resolve() == Path(expected_ps_home).resolve()
    assert data["case_tag"] == case
    assert data["other_case_only"] == ("from-first" if case == "first" else None)
    assert data["leaked_script_var"] is None


def test_persistent_host_syncs_added_changed_and_removed_env_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home_a = tmp_path / "home_a"
    home_b = tmp_path / "home_b"
    home_a.mkdir()
    home_b.mkdir()

    probe = tmp_path / "sync_probe.ps1"
    probe.write_text(
        "$snapshot = [ordered]@{\n"
        "    env_home = $env:HOME\n"
        "    ps_home = $HOME\n"
        "    temp_var = $env:WGSE_PS_TEMP_VAR\n"
        "    override_var = $env:WGSE_PS_OVERRIDE_VAR\n"
        "}\n"
        "Write-Output ($snapshot | ConvertTo-Json -Compress)\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("HOME", str(home_a))
    monkeypatch.setenv("USERPROFILE", str(home_a))
    monkeypatch.setenv("WGSE_PS_TEMP_VAR", "present")
    if os.name != "nt":
        monkeypatch.setenv("wgse_ps_case_probe", "lower")
        monkeypatch.setenv("WGSE_PS_CASE_PROBE", "upper")
    first = json.loads(
        run_powershell_file(
            str(POWERSHELL), probe, env={"WGSE_PS_OVERRIDE_VAR": "one"}, check=True
        ).stdout.strip()
    )

    monkeypatch.setenv("HOME", str(home_b))
    monkeypatch.setenv("USERPROFILE", str(home_b))
    monkeypatch.delenv("WGSE_PS_TEMP_VAR", raising=False)
    second = json.loads(
        run_powershell_file(str(POWERSHELL), probe, check=True).stdout.strip()
    )

    assert first["env_home"] == str(home_a)
    assert first["ps_home"] == str(home_a)
    assert first["temp_var"] == "present"
    assert first["override_var"] == "one"

    assert second["env_home"] == str(home_b)
    assert second["ps_home"] == str(home_b)
    assert second["temp_var"] is None
    assert second["override_var"] is None

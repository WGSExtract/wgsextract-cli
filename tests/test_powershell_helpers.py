"""Regressions for the persistent PowerShell test host (#2586)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

from tests.powershell_helpers import close_powershell_sessions, run_powershell_file

POWERSHELL = shutil.which("pwsh") or shutil.which("powershell.exe")
pytestmark = pytest.mark.skipif(not POWERSHELL, reason="PowerShell is unavailable")


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


# ---------------------------------------------------------------------------
# Requirement 1: Direct console output capture and framed control channel
# ---------------------------------------------------------------------------


def test_persistent_host_captures_direct_console_writes_without_desync(
    tmp_path: Path,
) -> None:
    console_script = tmp_path / "console_writer.ps1"
    console_script.write_text(
        "[Console]::WriteLine('direct-console-stdout')\n"
        '[Console]::WriteLine(\'{"returncode":99,"stdout":"spoofed"}\')\n'
        "[Console]::Error.WriteLine('direct-console-stderr')\n"
        "Write-Host 'host-stream-line'\n"
        "Write-Warning 'warn-stream-line'\n"
        "Write-Output 'pipeline-stdout'\n",
        encoding="utf-8",
    )
    followup_script = tmp_path / "followup.ps1"
    followup_script.write_text("Write-Output 'second-call-ok'\n", encoding="utf-8")

    first = run_powershell_file(str(POWERSHELL), console_script, check=True)
    second = run_powershell_file(str(POWERSHELL), followup_script, check=True)

    assert "direct-console-stdout" in first.stdout
    assert '{"returncode":99,"stdout":"spoofed"}' in first.stdout
    assert first.stdout.count("host-stream-line") == 1
    assert first.stdout.count("WARNING: warn-stream-line") == 1
    assert "pipeline-stdout" in first.stdout
    assert "direct-console-stderr" in first.stderr
    assert second.stdout.strip() == "second-call-ok"
    assert second.stderr == ""


def test_persistent_host_framing_survives_raw_stdout_writes(tmp_path: Path) -> None:
    raw_script = tmp_path / "raw_stdout.ps1"
    raw_script.write_text(
        "$stream = [Console]::OpenStandardOutput()\n"
        '$chunk = [System.Text.Encoding]::UTF8.GetBytes(("X" * 16384) + "`n")\n'
        "for ($i = 0; $i -lt 10; $i++) { $stream.Write($chunk, 0, $chunk.Length) }\n"
        '$tail = [System.Text.Encoding]::UTF8.GetBytes("raw-line`nraw-no-newline")\n'
        "$stream.Write($tail, 0, $tail.Length)\n"
        "$stream.Flush()\n"
        "Write-Output 'after-raw'\n",
        encoding="utf-8",
    )
    followup_script = tmp_path / "after_raw_followup.ps1"
    followup_script.write_text("Write-Output 'still-in-sync'\n", encoding="utf-8")

    first = run_powershell_file(str(POWERSHELL), raw_script, check=True)
    second = run_powershell_file(str(POWERSHELL), followup_script, check=True)

    assert first.stdout.count("X" * 16384) == 10
    assert "raw-line" in first.stdout
    assert "raw-no-newline" in first.stdout
    assert "after-raw" in first.stdout
    assert second.stdout.strip() == "still-in-sync"
    assert second.stderr == ""


# ---------------------------------------------------------------------------
# Requirement 2: Per-request full environment and home synchronization
# ---------------------------------------------------------------------------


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
        "    ps_module_path = $env:PSModulePath\n"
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
    assert data["ps_module_path"]
    expected_ps_home = (
        os.environ["USERPROFILE"] if os.name == "nt" else os.environ["HOME"]
    )
    assert data["ps_home"] == expected_ps_home
    assert data["tilde_home"] is not None
    assert Path(data["tilde_home"]).resolve() == Path(expected_ps_home).resolve()
    assert data["case_tag"] == case
    assert data["other_case_only"] == ("from-first" if case == "first" else None)
    assert data["leaked_script_var"] is None


def test_persistent_host_syncs_added_changed_removed_and_case_distinct_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home_a = tmp_path / "home_a"
    home_b = tmp_path / "home_b"
    home_a.mkdir()
    home_b.mkdir()

    probe = tmp_path / "sync_probe.ps1"
    probe.write_text(
        "$procEnv = [Environment]::GetEnvironmentVariables('Process')\n"
        "$lower = if ($procEnv.Contains('wgse_ps_case_probe')) { [string]$procEnv['wgse_ps_case_probe'] } else { $null }\n"
        "$upper = if ($procEnv.Contains('WGSE_PS_CASE_PROBE')) { [string]$procEnv['WGSE_PS_CASE_PROBE'] } else { $null }\n"
        "$snapshot = [ordered]@{\n"
        "    env_home = $env:HOME\n"
        "    ps_home = $HOME\n"
        "    tilde_home = (Resolve-Path '~').Path\n"
        "    temp_var = $env:WGSE_PS_TEMP_VAR\n"
        "    override_var = $env:WGSE_PS_OVERRIDE_VAR\n"
        "    lower_case = $lower\n"
        "    upper_case = $upper\n"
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
    else:
        monkeypatch.setenv("wgse_ps_case_probe", "win-initial")
    first = json.loads(
        run_powershell_file(
            str(POWERSHELL),
            probe,
            env={
                "WGSE_PS_OVERRIDE_VAR": "one",
                **({"WGSE_PS_CASE_PROBE": "win-overridden"} if os.name == "nt" else {}),
            },
            check=True,
        ).stdout.strip()
    )

    monkeypatch.setenv("HOME", str(home_b))
    monkeypatch.setenv("USERPROFILE", str(home_b))
    monkeypatch.delenv("WGSE_PS_TEMP_VAR", raising=False)
    if os.name != "nt":
        monkeypatch.delenv("wgse_ps_case_probe", raising=False)
    second = json.loads(
        run_powershell_file(str(POWERSHELL), probe, check=True).stdout.strip()
    )

    assert first["env_home"] == str(home_a)
    assert first["ps_home"] == str(home_a)
    assert Path(first["tilde_home"]).resolve() == home_a.resolve()
    assert first["temp_var"] == "present"
    assert first["override_var"] == "one"
    if os.name != "nt":
        assert first["lower_case"] == "lower"
        assert first["upper_case"] == "upper"
    else:
        assert first["upper_case"] == "win-overridden"

    assert second["env_home"] == str(home_b)
    assert second["ps_home"] == str(home_b)
    assert Path(second["tilde_home"]).resolve() == home_b.resolve()
    assert second["temp_var"] is None
    assert second["override_var"] is None
    if os.name != "nt":
        assert second["lower_case"] is None
        assert second["upper_case"] == "upper"


# ---------------------------------------------------------------------------
# Requirement 3: Accurate pwsh -File exit-status semantics
# ---------------------------------------------------------------------------


def test_persistent_host_matches_pwsh_file_exit_status_semantics(
    tmp_path: Path,
) -> None:
    py = _ps_quote(sys.executable)
    child = tmp_path / "child_exit_5.ps1"
    child.write_text("exit 5\n", encoding="utf-8")
    child_q = _ps_quote(str(child))

    cases: list[tuple[str, str, int, str, str]] = [
        (
            "handled_native_failure",
            f"& {py} -c 'import sys; sys.exit(7)'\nWrite-Output 'handled failure'\n",
            0,
            "handled failure",
            "",
        ),
        (
            "native_failure_last_statement",
            f"& {py} -c 'import sys; sys.exit(7)'\n",
            0,
            "",
            "",
        ),
        (
            "native_failure_then_exit_0",
            f"& {py} -c 'import sys; sys.exit(7)'\nexit 0\n",
            0,
            "",
            "",
        ),
        (
            "native_failure_then_bare_exit",
            f"& {py} -c 'import sys; sys.exit(7)'\nexit\n",
            0,
            "",
            "",
        ),
        (
            "native_failure_then_exit_lastexitcode",
            f"& {py} -c 'import sys; sys.exit(7)'\nexit $LASTEXITCODE\n",
            7,
            "",
            "",
        ),
        (
            "explicit_exit_9",
            "Write-Output 'before-exit'\nexit 9\n",
            9,
            "before-exit",
            "",
        ),
        (
            "function_exit_5",
            "function Stop-Now { exit 5 }\nStop-Now\nWrite-Output 'unreachable'\n",
            5,
            "",
            "",
        ),
        (
            "nested_script_exit_5",
            f'& {child_q}\nWrite-Output "after:$LASTEXITCODE"\n',
            0,
            "after:5",
            "",
        ),
        ("terminating_throw", "throw 'boom-error'\n", 1, "", "boom-error"),
        (
            "caught_throw",
            "try { throw 'boom-error' } catch { Write-Output 'caught' }\n",
            0,
            "caught",
            "",
        ),
        (
            "terminating_error_action_stop",
            "$ErrorActionPreference = 'Stop'\nWrite-Error 'fatal-write-error'\n",
            1,
            "",
            "fatal-write-error",
        ),
        # Must immediately follow the ErrorActionPreference='Stop' case to prove
        # per-request runspace isolation prevents ErrorActionPreference leakage.
        (
            "non_terminating_write_error",
            "Write-Error 'non-terminating-err'\nWrite-Output 'kept-going'\n",
            0,
            "kept-going",
            "non-terminating-err",
        ),
        ("parse_error", "if ($true {\n", 1, "", ""),
    ]

    for name, code, expected_rc, expected_out, expected_err in cases:
        script = tmp_path / f"{name}.ps1"
        script.write_text(code, encoding="utf-8")
        result = run_powershell_file(str(POWERSHELL), script, check=(expected_rc == 0))
        assert result.returncode == expected_rc, (
            f"{name}: expected rc={expected_rc}, got {result.returncode} "
            f"(stdout={result.stdout!r}, stderr={result.stderr!r})"
        )
        if expected_out:
            assert expected_out in result.stdout, f"{name}: {result.stdout!r}"
        if expected_err:
            assert expected_err in result.stderr, f"{name}: {result.stderr!r}"
        if name == "parse_error":
            assert result.stderr.strip() != ""


# ---------------------------------------------------------------------------
# Requirement 4: Concurrent OS stderr draining and per-request attribution
# ---------------------------------------------------------------------------


def test_persistent_host_drains_large_raw_os_stderr_concurrently_without_deadlock(
    tmp_path: Path,
) -> None:
    emit_stderr_py = tmp_path / "emit_stderr.py"
    emit_stderr_py.write_text(
        "import sys\n"
        "sys.stderr.write('N' * 65536 + '\\nnative-child-err')\n"
        "sys.stderr.flush()\n",
        encoding="utf-8",
    )
    py = _ps_quote(sys.executable)
    emit_q = _ps_quote(str(emit_stderr_py))
    stderr_script = tmp_path / "large_stderr.ps1"
    stderr_script.write_text(
        "$err = [Console]::OpenStandardError()\n"
        '$block = [System.Text.Encoding]::UTF8.GetBytes(("E" * 16384) + "`n")\n'
        "for ($i = 0; $i -lt 16; $i++) { $err.Write($block, 0, $block.Length) }\n"
        '$tail = [System.Text.Encoding]::UTF8.GetBytes("raw-stderr-no-newline")\n'
        "$err.Write($tail, 0, $tail.Length)\n"
        "$err.Flush()\n"
        "$psi = New-Object System.Diagnostics.ProcessStartInfo\n"
        f"$psi.FileName = {py}\n"
        f"$psi.Arguments = '-S \"' + {emit_q} + '\"'\n"
        "$psi.UseShellExecute = $false\n"
        "$psi.RedirectStandardOutput = $false\n"
        "$psi.RedirectStandardError = $false\n"
        "$p = [System.Diagnostics.Process]::Start($psi)\n"
        "$p.WaitForExit()\n"
        "Write-Output 'stderr-drain-ok'\n",
        encoding="utf-8",
    )
    followup = tmp_path / "clean_followup.ps1"
    followup.write_text("Write-Output 'clean-after-stderr'\n", encoding="utf-8")

    first = run_powershell_file(
        str(POWERSHELL), stderr_script, timeout=20.0, check=True
    )
    second = run_powershell_file(str(POWERSHELL), followup, timeout=20.0, check=True)

    assert first.stdout.strip() == "stderr-drain-ok"
    assert first.stderr.count("E" * 16384) == 16
    assert "raw-stderr-no-newline" in first.stderr
    assert ("N" * 65536) in first.stderr
    assert "native-child-err" in first.stderr

    assert second.stdout.strip() == "clean-after-stderr"
    assert second.stderr == ""


# ---------------------------------------------------------------------------
# Requirement 5: Bounded timeout cleanup with descendant termination & recovery
# ---------------------------------------------------------------------------


def test_persistent_host_timeout_kills_descendants_and_recovers_bounded(
    tmp_path: Path,
) -> None:
    pid_file = tmp_path / "descendant.pid"
    child_py = tmp_path / "hold_pipes.py"
    child_py.write_text(
        "import os, sys, time\n"
        "with open(sys.argv[1], 'w', encoding='utf-8') as handle:\n"
        "    handle.write(str(os.getpid()))\n"
        "sys.stdout.write('child-holding-stdout\\n')\n"
        "sys.stdout.flush()\n"
        "sys.stderr.write('child-holding-stderr\\n')\n"
        "sys.stderr.flush()\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )

    hang_script = tmp_path / "spawn_descendant_and_hang.ps1"
    py = _ps_quote(sys.executable)
    child_script_q = _ps_quote(str(child_py))
    pid_file_q = _ps_quote(str(pid_file))
    hang_script.write_text(
        "$psi = New-Object System.Diagnostics.ProcessStartInfo\n"
        f"$psi.FileName = {py}\n"
        f"$psi.Arguments = '-S \"' + {child_script_q} + '\" \"' + {pid_file_q} + '\"'\n"
        "$psi.UseShellExecute = $false\n"
        "$psi.RedirectStandardOutput = $false\n"
        "$psi.RedirectStandardError = $false\n"
        "$child = [System.Diagnostics.Process]::Start($psi)\n"
        "Start-Sleep -Seconds 60\n",
        encoding="utf-8",
    )

    # Warm up the worker so startup time does not consume the short timeout.
    warmup = tmp_path / "warmup.ps1"
    warmup.write_text("Write-Output 'warm'\n", encoding="utf-8")
    assert (
        run_powershell_file(str(POWERSHELL), warmup, check=True).stdout.strip()
        == "warm"
    )

    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        run_powershell_file(str(POWERSHELL), hang_script, timeout=2.5)
    elapsed = time.monotonic() - started

    # Cleanup must stay strictly bounded rather than waiting for the 60s child.
    assert elapsed < 12.0, f"timeout cleanup took {elapsed:.2f}s"
    assert pid_file.is_file(), "descendant process did not start before timeout"
    child_pid = int(pid_file.read_text(encoding="utf-8").strip())

    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        try:
            proc = psutil.Process(child_pid)
            if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
                break
        except psutil.NoSuchProcess:
            break
        time.sleep(0.05)
    else:
        pytest.fail(f"descendant PID {child_pid} survived timeout cleanup")

    # Worker must recover cleanly on the very next call.
    recovery = tmp_path / "recovery.ps1"
    recovery.write_text("Write-Output 'recovered-ok'\n", encoding="utf-8")
    recovered = run_powershell_file(str(POWERSHELL), recovery, timeout=30.0, check=True)
    assert recovered.stdout.strip() == "recovered-ok"
    assert recovered.stderr == ""


# ---------------------------------------------------------------------------
# Wrapper-safe launching and parameter binding
# ---------------------------------------------------------------------------


def test_persistent_host_supports_wrapper_commands_and_quoted_paths(
    tmp_path: Path,
) -> None:
    probe = tmp_path / "wrapper_probe.ps1"
    probe.write_text(
        "param([string]$Label, [switch]$Enabled)\n"
        'Write-Output "$Label|$Enabled|$($env:WGSE_WRAPPER_MARKER)"\n',
        encoding="utf-8",
    )

    quoted_shell = f'"{POWERSHELL}"'
    try:
        res_quoted = run_powershell_file(
            quoted_shell, probe, "-Label", "quoted", "-Enabled", check=True
        )
        assert res_quoted.stdout.strip() == "quoted|True|"

        if os.name != "nt":
            env_bin = shutil.which("env")
            if env_bin:
                wrapper_cmd = (
                    f"{env_bin} WGSE_WRAPPER_MARKER=from-wrapper {quoted_shell}"
                )
                res_wrapper = run_powershell_file(
                    wrapper_cmd,
                    probe,
                    "-Label",
                    "wrapped",
                    "-Enabled:$false",
                    check=True,
                )
                assert res_wrapper.stdout.strip() == "wrapped|False|from-wrapper"
    finally:
        close_powershell_sessions()

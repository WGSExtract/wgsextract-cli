"""install_windows.bat --scope machine: the machine-wide layout it plans, and
that its elevated step changes nothing without an administrator."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
POWERSHELL = shutil.which("pwsh") or shutil.which("powershell.exe")
MACHINE_SCRIPT = ROOT / "scripts" / "windows_machine_install.ps1"
windows_only = pytest.mark.skipif(
    sys.platform != "win32", reason="install_windows.bat runs on Windows"
)


def _installer(*args: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["cmd.exe", "/d", "/c", str(ROOT / "install_windows.bat"), *args],
        cwd=ROOT,
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def _is_admin() -> bool:
    import ctypes

    return bool(ctypes.windll.shell32.IsUserAnAdmin())  # type: ignore[attr-defined]


@windows_only
def test_machine_scope_dry_run_plans_program_files_and_program_data(tmp_path):
    result = _installer(
        "--scope",
        "machine",
        "--dry-run",
        env={
            "ProgramW6432": str(tmp_path / "PF"),
            "ProgramData": str(tmp_path / "PD"),
            # The user's own Pixi settings never apply to a machine install.
            "PIXI_HOME": str(tmp_path / "mine"),
            "PIXI_CACHE_DIR": str(tmp_path / "mine-cache"),
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr
    out = result.stdout
    assert (
        f"Pixi cache:        {tmp_path / 'PD' / 'WGSExtract' / 'pixi' / 'cache'}" in out
    )
    assert (
        f"Pixi envs:         {tmp_path / 'PD' / 'WGSExtract' / 'pixi' / 'envs'}" in out
    )
    assert f"Program folder:    {tmp_path / 'PF' / 'WGSExtract' / 'CLI'}" in out
    assert f"Shared data:       {tmp_path / 'PD' / 'WGSExtract'}" in out
    assert str(tmp_path / "PF" / "WGSExtract" / "pixi" / "bin" / "pixi.exe") in out
    assert "mine" not in out
    assert not (tmp_path / "PF").exists() and not (tmp_path / "PD").exists()


@windows_only
def test_user_scope_dry_run_keeps_the_folder_layout(tmp_path):
    result = _installer("--scope", "user", "--dry-run", env={})
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Install for:" not in result.stdout
    assert str(ROOT / "tmp" / "pixi-envs" / "windows") in result.stdout


@windows_only
@pytest.mark.parametrize("args", [("--scope", "everyone"), ("--scope",)])
def test_scope_takes_user_or_machine(args):
    result = _installer(*args, "--dry-run", env={})
    assert result.returncode == 2
    assert "--scope takes user or machine" in result.stdout


@windows_only
@pytest.mark.skipif(not POWERSHELL, reason="PowerShell is unavailable")
@pytest.mark.parametrize("action", ["Prepare", "Finalize"])
def test_machine_steps_need_an_administrator(tmp_path, action):
    if _is_admin():
        pytest.skip("runs only as a standard user")
    result = subprocess.run(
        [
            str(POWERSHELL),
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(MACHINE_SCRIPT),
            "-Action",
            action,
            "-Source",
            str(ROOT),
            "-InstallDir",
            str(tmp_path / "PF" / "WGSExtract" / "CLI"),
            "-DataRoot",
            str(tmp_path / "PD" / "WGSExtract"),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 1
    assert "needs an administrator" in result.stderr
    assert not any(tmp_path.iterdir())


def test_machine_install_record_is_never_tracked():
    ignored = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "/install.toml" in ignored

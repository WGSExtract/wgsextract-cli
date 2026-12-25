"""install_windows.bat --scope machine: the machine-wide layout it plans, and
that its elevated step changes nothing without an administrator."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from wgsextract_cli.core.runtime_discovery import runtime_on_path
from wgsextract_cli.core.windows_arm64 import windows_native_machine

ROOT = Path(__file__).resolve().parents[1]
POWERSHELL = runtime_on_path("pwsh", "powershell.exe")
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
    if windows_native_machine() == 0xAA64:
        assert result.returncode == 1
        assert "Native Windows ARM64 (win-arm64) is not yet qualified." in result.stdout
        assert not (tmp_path / "PF").exists() and not (tmp_path / "PD").exists()
        return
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
    if windows_native_machine() == 0xAA64:
        assert result.returncode == 1
        assert "Native Windows ARM64 (win-arm64) is not yet qualified." in result.stdout
        return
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
@pytest.mark.parametrize("action", ["Prepare", "Finalize", "Uninstall"])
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


@windows_only
@pytest.mark.skipif(not POWERSHELL, reason="PowerShell is unavailable")
def test_copy_source_skips_only_top_level_data_folders(tmp_path):
    source, install = tmp_path / "src", tmp_path / "PF" / "CLI"
    for path in (
        "pixi.toml",
        "src/wgsextract_cli/core/mygenomes/catalog.py",
        "src/wgsextract_cli/assets/reference/data.txt",
        "reference/hg38.fa",
        "mygenomes/sample.bam",
        "tmp/scratch.txt",
        ".pixi/envs/default/python.exe",
        "gui/app/node_modules/x/index.js",
    ):
        (source / path).parent.mkdir(parents=True, exist_ok=True)
        (source / path).write_text("x", encoding="utf-8")
    # What an earlier install put in the program folder: kept, except stale files.
    for path in (".pixi/config.toml", "bin/wgsextract.cmd", "install.toml", "stale.py"):
        (install / path).parent.mkdir(parents=True, exist_ok=True)
        (install / path).write_text("x", encoding="utf-8")
    command = (
        f". '{MACHINE_SCRIPT}' -Action Prepare -Source '{source}' -InstallDir '{install}' "
        f"-DataRoot '{tmp_path / 'PD'}'; Copy-Source"
    )
    result = subprocess.run(
        [
            str(POWERSHELL),
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            command,
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    copied = {
        p.relative_to(install).as_posix() for p in install.rglob("*") if p.is_file()
    }
    assert copied == {
        "pixi.toml",
        "src/wgsextract_cli/core/mygenomes/catalog.py",
        "src/wgsextract_cli/assets/reference/data.txt",
        ".pixi/config.toml",
        "bin/wgsextract.cmd",
        "install.toml",
    }


def _fake_machine_install(tmp_path: Path, data_root: Path | None = None):
    vendor = tmp_path / "PF" / "WGSExtract"
    install = vendor / "CLI"
    data = tmp_path / "PD" / "WGSExtract"
    pixi = vendor / "pixi" / "bin" / "pixi.exe"
    for path in (
        install / "src" / "wgsextract_cli" / "cli.py",
        install / "bin" / "wgsextract.cmd",
        pixi,
        data / "pixi" / "envs" / "default" / "python.exe",
        data / "pixi" / "cache" / "pkgs" / "a.conda",
        data / "jartools" / "tool.jar",
        data / "config.toml",
        data / "reference" / "hg38.fa",
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x", encoding="utf-8")
    (data / "genomes").mkdir()
    record_root = data_root or data
    (install / "install.toml").write_text(
        f'scope = "machine"\ndata_root = {json.dumps(str(record_root))}\n'
        f"pixi = {json.dumps(str(pixi))}\n",
        encoding="utf-8",
    )
    return vendor, install, data


def _uninstall(install: Path, data: Path, *flags: str):
    # Dot-sourced, the script only defines its functions; the system PATH and
    # running programs are left alone here.
    command = (
        f". '{MACHINE_SCRIPT}' -Action Uninstall -InstallDir '{install}' -DataRoot '{data}' {' '.join(flags)}; "
        'function Remove-MachinePath([string]$Directory) { Write-Host "PATH-REMOVED $Directory" }; '
        "function Stop-InstalledProcesses([string[]]$Roots) { }; "
        "try { Uninstall-Machine } catch { [Console]::Error.WriteLine($_.Exception.Message); exit 1 }"
    )
    return subprocess.run(
        [
            str(POWERSHELL),
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            command,
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


@windows_only
@pytest.mark.skipif(not POWERSHELL, reason="PowerShell is unavailable")
def test_machine_uninstall_removes_programs_and_keeps_shared_data(tmp_path):
    vendor, install, data = _fake_machine_install(tmp_path)
    (vendor / "WGSExtract.exe").write_text("the desktop app", encoding="utf-8")
    result = _uninstall(install, data)
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"PATH-REMOVED {install / 'bin'}" in result.stdout
    assert not install.exists() and not (vendor / "pixi").exists()
    assert not (data / "pixi").exists() and not (data / "jartools").exists()
    assert not (data / "genomes").exists()
    assert (data / "config.toml").is_file()
    assert (data / "reference" / "hg38.fa").is_file()
    # The desktop app, installed for every user, shares the vendor folder.
    assert (vendor / "WGSExtract.exe").is_file()


@windows_only
@pytest.mark.skipif(not POWERSHELL, reason="PowerShell is unavailable")
def test_machine_uninstall_can_remove_config_and_shared_data(tmp_path):
    vendor, install, data = _fake_machine_install(tmp_path)
    result = _uninstall(install, data, "-RemoveConfig", "-RemoveSharedData")
    assert result.returncode == 0, result.stdout + result.stderr
    assert not data.exists() and not vendor.exists()


@windows_only
@pytest.mark.skipif(not POWERSHELL, reason="PowerShell is unavailable")
def test_machine_uninstall_refuses_a_data_folder_it_did_not_make(tmp_path):
    other = tmp_path / "PD" / "Other"
    _, install, data = _fake_machine_install(tmp_path, data_root=other)
    other.mkdir(parents=True)
    (other / "pixi").mkdir()
    result = _uninstall(install, data)
    assert result.returncode == 1
    assert "not a WGSExtract folder" in result.stderr
    assert (other / "pixi").exists() and install.exists()


@windows_only
@pytest.mark.skipif(not POWERSHELL, reason="PowerShell is unavailable")
def test_machine_uninstall_needs_an_install_record(tmp_path):
    _, install, data = _fake_machine_install(tmp_path)
    (install / "install.toml").unlink()
    result = _uninstall(install, data)
    assert result.returncode == 1
    assert "No machine-wide install was found" in result.stderr
    assert (data / "pixi").exists()


@windows_only
@pytest.mark.parametrize("succeeds", [True, False])
def test_machine_uninstall_run_from_the_folder_it_removes(tmp_path, succeeds):
    # The uninstaller deletes its own folder: cmd must not read it again after.
    install = tmp_path / "PF" / "WGSExtract" / "CLI"
    (install / "scripts").mkdir(parents=True)
    shutil.copy(ROOT / "uninstall_windows.bat", install)
    (install / "install.toml").write_text('scope = "machine"\n', encoding="utf-8")
    # Stands in for the elevated step: removes the program folder, or fails.
    (install / "scripts" / "windows_machine_install.ps1").write_text(
        "param($Action, $InstallDir, $DataRoot)\n"
        + (
            "Remove-Item -LiteralPath $InstallDir -Recurse -Force\n"
            if succeeds
            else "[Console]::Error.WriteLine('ERROR: it failed'); exit 1\n"
        ),
        encoding="utf-8",
    )
    result = subprocess.run(
        ["cmd.exe", "/d", "/c", str(install / "uninstall_windows.bat"), "--yes"],
        cwd=tmp_path,
        env={
            **os.environ,
            "ProgramW6432": str(tmp_path / "PF"),
            "ProgramData": str(tmp_path / "PD"),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    output = result.stdout + result.stderr
    assert "cannot find the path" not in output
    if succeeds:
        assert result.returncode == 0, output
        assert "Uninstall complete." in output
        assert not install.exists()
    else:
        assert result.returncode == 1, output
        assert "Uninstall complete." not in output
        assert install.exists()


@windows_only
def test_machine_uninstall_dry_run_lists_what_it_removes_and_keeps(tmp_path):
    result = subprocess.run(
        [
            "cmd.exe",
            "/d",
            "/c",
            str(ROOT / "uninstall_windows.bat"),
            "--scope",
            "machine",
            "--dry-run",
        ],
        cwd=ROOT,
        env={
            **os.environ,
            "ProgramW6432": str(tmp_path / "PF"),
            "ProgramData": str(tmp_path / "PD"),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (
        f"Program folder:    {tmp_path / 'PF' / 'WGSExtract' / 'CLI'}" in result.stdout
    )
    assert "config.toml (kept)" in result.stdout
    assert r"\genomes (kept)" in result.stdout
    assert not (tmp_path / "PF").exists()


@pytest.mark.skipif(not POWERSHELL, reason="PowerShell is unavailable")
@pytest.mark.parametrize("list_result", ["releases", "failure", "empty"])
def test_2850_windows_data_latest_falls_back_to_cli_release(
    tmp_path: Path, list_result: str
) -> None:
    import hashlib

    from tests.installer_release_helpers import releases_list

    payload = tmp_path / "releases.json"
    payload.write_text(
        json.dumps(releases_list() if list_result == "releases" else []),
        encoding="utf-8",
    )
    archive = tmp_path / "source.zip"
    archive.write_bytes(b"source archive fixture")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    source = (ROOT / "install_windows.bat").read_text(encoding="utf-8")
    functions = source[
        source.index("function Request(") : source.index(
            "function Enable-DurablePublication"
        )
    ]
    script = tmp_path / "latest.ps1"
    failure = (
        "throw 'API unavailable'"
        if list_result == "failure"
        else f"return Get-Content -Raw -LiteralPath '{payload}'"
    )
    script.write_text(
        "$ErrorActionPreference = 'Stop'\n"
        + functions
        + "\n$LegacyDigests = @{}\n"
        + "$env:WGSE_REPO_URL = 'https://github.com/WGSExtract/wgsextract-cli'\n"
        + "$env:WGSE_REQUESTED_REF = 'latest'\n"
        + "$env:WGSE_BOOTSTRAP_ARCHIVE_URL = ''; $env:WGSE_BOOTSTRAP_SHA256 = ''\n"
        + "function Request([hashtable]$Options) {\n"
        + "  $url = $Options.Uri\n"
        + "  if ($url -like '*/releases/latest') { return [uri]'https://github.com/WGSExtract/wgsextract-cli/releases/tag/reference-bootstrap-v1.0.3' }\n"
        + "  if ($url -eq 'https://api.github.com/repos/WGSExtract/wgsextract-cli/releases?per_page=100') { "
        + failure
        + " }\n"
        + f"  if ($url -like '*/v0.18.0/wgsextract-cli-source.zip.sha256') {{ return '{digest}' }}\n"
        + f"  if ($url -like '*/v0.18.0/wgsextract-cli-source.zip') {{ Copy-Item -LiteralPath '{archive}' -Destination $Options.OutFile; return }}\n"
        + '  throw "unexpected request: $url"\n}\n'
        + f"Get-Archive '{tmp_path / 'download.zip'}'\n",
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
        assert "/releases/download/v0.18.0/wgsextract-cli-source.zip" in result.stdout
        assert digest in result.stdout
    else:
        assert result.returncode != 0
        assert "Could not determine latest release tag" in result.stderr
        assert "WGSEXTRACT_RELEASE_TAG" in result.stderr


@pytest.mark.skipif(not POWERSHELL, reason="PowerShell is unavailable")
def test_3007_machine_launcher_pins_default(tmp_path):
    source = MACHINE_SCRIPT.read_text(encoding="utf-8")
    function = source.split("function Write-Launcher {", 1)[1].split(
        "\nfunction Write-MachineConfig", 1
    )[0]
    script = tmp_path / "launcher.ps1"
    pixi = tmp_path / "pixi.exe"
    pixi.write_text("test executable")
    script.write_text(
        "param($InstallDir, $DataRoot, $PixiExe)\n"
        "function Write-Utf8File($Path, $Value) { [IO.File]::WriteAllText($Path, $Value) }\n"
        "function Write-Launcher {" + function + "\nWrite-Launcher\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [
            str(POWERSHELL),
            "-NoProfile",
            "-File",
            str(script),
            str(tmp_path),
            str(tmp_path / "data"),
            str(pixi),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    launcher = (tmp_path / "bin/wgsextract.cmd").read_text()
    assert "--environment default" in launcher
    assert f'--manifest-path "{tmp_path / "pixi.toml"}"' in launcher


@pytest.mark.skipif(not POWERSHELL, reason="PowerShell is unavailable")
def test_3007_failed_setup_capture_preserves_record_and_requests_setup(tmp_path):
    source = (
        ROOT / "gui/examples/WGSExtract/scripts/windows/setup-wgsextract-pixi.ps1"
    ).read_text()
    block = source.split("    Push-Location $appDir\n    $previousConsoleEncoding", 1)[
        1
    ].split("    $manifestItems =", 1)[0]
    record = tmp_path / ".pixi/wgsextract-activation.json"
    record.parent.mkdir()
    record.write_text('{"prefix":"old dev"}')
    pixi = tmp_path / "pixi.ps1"
    pixi.write_text("$global:LASTEXITCODE = 1\n")
    script = tmp_path / "capture.ps1"
    script.write_text(
        "param($appDir, $pixi)\nPush-Location $appDir\n$previousConsoleEncoding"
        + block,
        encoding="utf-8",
    )
    result = subprocess.run(
        [str(POWERSHELL), "-NoProfile", "-File", str(script), str(tmp_path), str(pixi)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert record.read_text() == '{"prefix":"old dev"}'
    assert "Run Setup again" in result.stdout
    assert "commands will continue" not in result.stdout

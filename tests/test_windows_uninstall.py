import hashlib
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
POWERSHELL = shutil.which("pwsh") or shutil.which("powershell.exe")
pytestmark = pytest.mark.skipif(not POWERSHELL, reason="PowerShell is unavailable")


def powershell(
    script: Path,
    *args: str,
    home: Path,
    env: dict[str, str] | None = None,
    shell: str | None = None,
) -> subprocess.CompletedProcess[str]:
    home.mkdir(parents=True, exist_ok=True)
    return subprocess.run(
        [
            shell or str(POWERSHELL),
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            *args,
        ],
        env={
            **os.environ,
            "HOME": str(home),
            "USERPROFILE": str(home),
            "LOCALAPPDATA": str(home / "Local"),
            "APPDATA": str(home / "Roaming"),
            "XDG_CACHE_HOME": str(home / "cache"),
            "POWERSHELL_TELEMETRY_OPTOUT": "1",
            **(env or {}),
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=30,
    )


@pytest.mark.parametrize("remove", [False, True])
@pytest.mark.parametrize("data", [False, True])
def test_1087_windows_full_removal_cleans_owned_config_but_preserves_data(
    tmp_path: Path, remove: bool, data: bool
) -> None:
    home = tmp_path / "lab user"
    workspace = home / "wgs-extract"
    workspace.mkdir(parents=True)
    config = workspace / "config.toml"
    config.write_text("cpu_threads = 2\n", encoding="utf-8")
    marker = workspace / ".users-workspace"
    marker.write_text("WGS Extract users workspace\n", encoding="utf-8")
    sample = workspace / "mygenomes" / "sample.bam"
    if data:
        sample.parent.mkdir()
        sample.write_bytes(b"keep")

    result = powershell(
        ROOT / "scripts/remove_users_workspace_config.ps1",
        "-Workspace",
        str(workspace),
        *(["-RemoveConfig"] if remove else []),
        home=home,
    )

    assert result.returncode == 0, result.stderr
    assert config.exists() is not remove
    if data:
        assert sample.read_bytes() == b"keep"
        assert marker.is_file()
    elif remove:
        assert not workspace.exists()
    else:
        assert marker.is_file()


@pytest.mark.parametrize(
    "marker", [None, "", "Not a WGS workspace\n", "wgs extract users workspace\n"]
)
def test_1087_windows_uninstall_keeps_unmarked_workspace_config(
    tmp_path: Path, marker: str | None
) -> None:
    workspace = tmp_path / "unmarked"
    workspace.mkdir()
    config = workspace / "config.toml"
    config.write_text("unrelated = true\n", encoding="utf-8")
    if marker is not None:
        (workspace / ".users-workspace").write_text(marker, encoding="utf-8")
    result = powershell(
        ROOT / "scripts/remove_users_workspace_config.ps1",
        "-Workspace",
        str(workspace),
        "-RemoveConfig",
        home=tmp_path / "home",
    )
    assert result.returncode == 0, result.stderr
    assert config.read_text(encoding="utf-8") == "unrelated = true\n"


@pytest.mark.parametrize("config_link", [False, True])
def test_1717_windows_uninstall_refuses_workspace_links(
    tmp_path: Path, config_link: bool
) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    config = shared / "config.toml"
    config.write_text("cpu_threads = 3\n", encoding="utf-8")
    (shared / ".users-workspace").write_text(
        "WGS Extract users workspace\n", encoding="utf-8"
    )
    workspace = tmp_path / "workspace"
    link = workspace
    try:
        if config_link:
            workspace.mkdir()
            shutil.copyfile(shared / ".users-workspace", workspace / ".users-workspace")
            link = workspace / "config.toml"
            link.symlink_to(config)
        else:
            link.symlink_to(shared, target_is_directory=True)
    except OSError:
        pytest.skip("directory links unavailable")
    result = powershell(
        ROOT / "scripts/remove_users_workspace_config.ps1",
        "-Workspace",
        str(workspace),
        "-RemoveConfig",
        home=tmp_path / "home",
    )
    assert result.returncode != 0
    assert link.is_symlink()
    assert config.read_text(encoding="utf-8") == "cpu_threads = 3\n"


@pytest.mark.skipif(sys.platform != "win32", reason="requires native cmd.exe")
def test_1087_windows_batch_full_removal_reaches_workspace_cleanup(
    tmp_path: Path,
) -> None:
    install = tmp_path / "install"
    (install / "scripts").mkdir(parents=True)
    shutil.copy2(ROOT / "uninstall_windows.bat", install)
    shutil.copy2(
        ROOT / "scripts/remove_users_workspace_config.ps1", install / "scripts"
    )
    shutil.copy2(ROOT / "scripts/windows_install_layout.ps1", install / "scripts")
    home = tmp_path / "lab user"
    workspace = home / "wgs-extract"
    workspace.mkdir(parents=True)
    (workspace / "config.toml").write_text("cpu_threads = 2\n", encoding="utf-8")
    (workspace / ".users-workspace").write_text(
        "WGS Extract users workspace\n", encoding="utf-8"
    )
    cache = install / "tmp" / "cache"
    help_cache = cache / "cli" / "version-registry"
    help_cache.mkdir(parents=True)
    (help_cache / "help-index.json").write_text("{}", encoding="utf-8")
    marker = install / "tmp" / ".managed-help-cache"
    marker.touch()
    unrelated = cache / "other"
    unrelated.touch()
    result = subprocess.run(
        [
            "cmd.exe",
            "/d",
            "/c",
            str(install / "uninstall_windows.bat"),
            "--yes",
            "--remove-config",
        ],
        env={
            **os.environ,
            "USERPROFILE": str(home),
            "HOME": str(home),
            "LOCALAPPDATA": str(home / "Local"),
            "APPDATA": str(home / "Roaming"),
            "PIXI_HOME": str(home / ".pixi"),
        },
        capture_output=True,
        text=True,
        encoding="oem",
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert not workspace.exists()
    assert not marker.exists()
    assert not help_cache.exists()
    assert unrelated.exists()


@pytest.mark.parametrize("shell_name", ["powershell.exe", "pwsh"])
@pytest.mark.parametrize(
    "scenario", ["clean", "pre-existing-home", "shared-bin", "retry"]
)
def test_1717_windows_pixi_ownership_round_trips_across_install_and_update(
    tmp_path: Path, shell_name: str, scenario: str
) -> None:
    if sys.platform != "win32" and shell_name == "powershell.exe":
        pytest.skip("Windows PowerShell 5.1 requires native Windows")
    shell = shutil.which(shell_name)
    if not shell:
        pytest.fail(f"{shell_name} is required for the ownership round-trip test")
    shared_bin = scenario == "shared-bin"
    preexisting_home = scenario == "pre-existing-home"
    helper = ROOT / "scripts/windows_install_layout.ps1"
    project = tmp_path / "source"
    project.mkdir()
    home = tmp_path / "lab user"
    pixi_bin = home / ".pixi" / "bin"
    other_tool = pixi_bin / "uv.exe"
    pixi = pixi_bin / "pixi.exe"
    env = {
        "PIXI_HOME": "",
        "PIXI_CACHE_DIR": str(tmp_path / "cache"),
        "PIXI_PROJECT_ENVIRONMENT_DIR": str(tmp_path / "envs"),
        "LOCALAPPDATA": "" if shared_bin else str(home / "Local"),
    }

    if preexisting_home:
        pixi_bin.parent.mkdir(parents=True)

    def run(action: str, *args: str) -> subprocess.CompletedProcess[str]:
        return powershell(
            helper,
            "-Action",
            action,
            "-Root",
            str(project),
            *args,
            home=home,
            env=env,
            shell=shell,
        )

    layout_file = project / "tmp/.wgse-windows-install.json"
    record = run("Record")
    assert record.returncode == 0, record.stderr
    recorded = json.loads(layout_file.read_text(encoding="utf-8-sig"))
    assert recorded["newPixiHome"] is not preexisting_home
    pixi_bin.mkdir(parents=True)
    pixi.write_bytes(b"pixi")
    (pixi_bin.parent / "envs").mkdir()
    if shared_bin:
        other_tool.write_bytes(b"keep")
    else:
        (home / "Local/rattler/cache/uv-cache").mkdir(parents=True)
    # Exercise recording a PATH entry only when removal cannot touch the host registry.
    confirmed = run(
        "RecordPixi",
        "-Path",
        str(pixi),
        *(["-PathEntryAdded"] if preexisting_home else []),
    )
    assert confirmed.returncode == 0, confirmed.stderr
    installed = json.loads(layout_file.read_text(encoding="utf-8-sig"))
    assert installed["ownedPixi"] == str(pixi)
    assert installed["ownsPixiHome"] is not preexisting_home
    updated = run("Record")
    assert updated.returncode == 0, updated.stderr
    reloaded = json.loads(layout_file.read_text(encoding="utf-8-sig"))
    assert reloaded["ownedPixi"] == str(pixi)
    assert reloaded["ownsPixiHome"] is not preexisting_home
    assert reloaded["ownedPixiPathEntry"] is preexisting_home
    if scenario == "retry":
        pixi.unlink()
    result = run("RemovePixi")

    assert result.returncode == 0, result.stderr
    assert not pixi.exists()
    if shared_bin:
        assert other_tool.read_bytes() == b"keep"
    elif preexisting_home:
        assert pixi_bin.parent.is_dir()
    else:
        assert not pixi_bin.parent.exists()
        assert not (home / "Local/rattler").exists()


@pytest.mark.parametrize(
    "cache_data", ["packages", "another-environment", "nested-kept-cache"]
)
def test_1717_windows_uninstall_uses_recorded_custom_pixi_paths(
    tmp_path: Path, cache_data: str
) -> None:
    helper = ROOT / "scripts/windows_install_layout.ps1"
    root = tmp_path / "source"
    root.mkdir()
    home = tmp_path / "lab user"
    cache = tmp_path / "other cache"
    envs = tmp_path / "shared envs"
    own = envs / "wgsextract-123"
    if cache_data == "nested-kept-cache":
        cache = own / "envs/default/cache"
    env = {"PIXI_CACHE_DIR": str(cache), "PIXI_PROJECT_ENVIRONMENT_DIR": str(envs)}
    manifest = root / "pixi.toml"
    manifest.touch()

    record = powershell(
        helper, "-Action", "Record", "-Root", str(root), home=home, env=env
    )
    assert record.returncode == 0, record.stderr
    cache.mkdir(parents=True)
    (cache / "pkgs").mkdir()
    other_cache_env = cache / "pkgs/other-project/envs/default/conda-meta"
    if cache_data == "another-environment":
        other_cache_env.mkdir(parents=True)
    for name, owner in [
        ("wgsextract-123", manifest),
        ("other-456", tmp_path / "other/pixi.toml"),
    ]:
        metadata = envs / name / "envs/default/conda-meta"
        metadata.mkdir(parents=True)
        (metadata / "pixi").write_text(
            json.dumps({"manifest_path": str(owner)}), encoding="utf-8"
        )
    result = powershell(
        helper,
        "-Action",
        "RemoveProject",
        "-Root",
        str(root),
        *(["-KeepCache"] if cache_data == "nested-kept-cache" else []),
        home=home,
    )

    assert result.returncode == 0, result.stderr
    assert cache.exists() is (cache_data != "packages")
    assert own.exists() is (cache_data == "nested-kept-cache")
    if cache_data == "another-environment":
        assert other_cache_env.is_dir()
    assert (envs / "other-456/envs/default/conda-meta/pixi").is_file()


@pytest.mark.parametrize("protected", [False, True])
def test_1717_windows_uninstall_refuses_a_replaced_cache_link(
    tmp_path: Path, protected: bool
) -> None:
    helper = ROOT / "scripts/windows_install_layout.ps1"
    root = tmp_path / "source"
    root.mkdir()
    home = tmp_path / "home"
    shared = tmp_path / "data"
    shared.mkdir()
    sample = shared / "keep.bam"
    sample.write_bytes(b"keep")
    cache = tmp_path / "cache"
    record = powershell(
        helper,
        "-Action",
        "Record",
        "-Root",
        str(root),
        home=home,
        env={
            "PIXI_CACHE_DIR": str(cache),
            "PIXI_PROJECT_ENVIRONMENT_DIR": str(tmp_path / "envs"),
        },
    )
    assert record.returncode == 0, record.stderr
    try:
        cache.symlink_to(shared, target_is_directory=True)
    except OSError:
        pytest.skip("directory links unavailable")

    result = powershell(
        helper,
        "-Action",
        "RemoveProject",
        "-Root",
        str(root),
        home=home,
        env={"LOCALAPPDATA": str(cache)} if protected else None,
    )

    assert result.returncode != 0
    assert ("protected path" if protected else "reparse point") in result.stderr
    assert sample.read_bytes() == b"keep"


@pytest.mark.skipif(sys.platform != "win32", reason="requires native cmd.exe")
@pytest.mark.parametrize("script", ["install_windows.bat", "uninstall_windows.bat"])
def test_1717_windows_batch_reports_literal_option_text(
    tmp_path: Path, script: str
) -> None:
    installer = tmp_path / script
    shutil.copy2(ROOT / script, installer)
    literal = "--unknown&(literal)"

    result = subprocess.run(
        f'cmd.exe /d /s /c ""{installer}" "{literal}""',
        capture_output=True,
        text=True,
        encoding="oem",
        check=False,
        timeout=30,
    )

    assert result.returncode == 2, result.stdout + result.stderr
    assert f"Unknown option: {literal}" in result.stdout


@pytest.mark.skipif(sys.platform != "win32", reason="requires native cmd.exe")
def test_1717_windows_standalone_archive_digest_allows_safe_retry(
    tmp_path: Path,
) -> None:
    if not shutil.which("pixi"):
        pytest.skip("standalone install smoke requires a real Pixi on PATH")
    root = tmp_path / "source & tools"
    root.mkdir()
    installer = root / "install_windows.bat"
    shutil.copy2(ROOT / installer.name, installer)
    home = tmp_path / "lab user"
    home.mkdir()
    source = tmp_path / "source.zip"
    with zipfile.ZipFile(source, "w") as archive:
        for path in (
            "pixi.toml",
            "pixi.lock",
            "pyproject.toml",
            "src/wgsextract_cli/__init__.py",
            "scripts/bootstrap_windows_prereqs.ps1",
            "scripts/windows_install_layout.ps1",
        ):
            archive.write(ROOT / path, f"wgsextract-cli/{path}")
    env = {
        **os.environ,
        "USERPROFILE": str(home),
        "LOCALAPPDATA": str(home / "Local"),
        "PIXI_HOME": str(home / ".pixi"),
        "PIXI_CACHE_DIR": str(root / "cache"),
        "PIXI_PROJECT_ENVIRONMENT_DIR": str(root / "envs"),
        "WGSEXTRACT_ARCHIVE_URL": str(source),
    }

    def install(digest: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            f'cmd.exe /d /s /c ""{installer}" --skip-pixi-install '
            f'--skip-pixi-bootstrap --skip-checks --archive-sha256 {digest}"',
            env=env,
            capture_output=True,
            text=True,
            encoding="oem",
            check=False,
            timeout=60,
        )

    wrong = install("0" * 64)
    assert wrong.returncode != 0
    assert "SHA-256 verification failed" in wrong.stderr
    assert not (root / "pixi.toml").exists()
    assert not (root / ".wgse-bootstrap").exists()

    verified = install(hashlib.sha256(source.read_bytes()).hexdigest().upper())
    assert verified.returncode == 0, verified.stdout + verified.stderr
    assert (root / "pixi.toml").is_file()
    assert not (root / ".wgse-bootstrap").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="requires native cmd.exe")
def test_1717_windows_missing_digest_does_not_consume_dry_run(tmp_path: Path) -> None:
    installer = tmp_path / "install_windows.bat"
    shutil.copy2(ROOT / installer.name, installer)
    (tmp_path / "pixi.toml").touch()

    result = subprocess.run(
        f'cmd.exe /d /s /c ""{installer}" --archive-sha256 --dry-run"',
        capture_output=True,
        text=True,
        encoding="oem",
        check=False,
        timeout=30,
    )

    assert result.returncode == 2, result.stdout + result.stderr
    assert "requires a trusted" in result.stdout
    assert not (tmp_path / "tmp").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="requires native cmd.exe")
@pytest.mark.parametrize("root", ["--msys2-backup", "--dry-run"])
def test_1717_windows_uninstall_distinguishes_msys2_path_from_option(
    tmp_path: Path, root: str
) -> None:
    installer = tmp_path / "uninstall_windows.bat"
    shutil.copy2(ROOT / installer.name, installer)

    result = subprocess.run(
        f'cmd.exe /d /s /c ""{installer}" --remove-msys2 --msys2-root {root} --dry-run"',
        capture_output=True,
        text=True,
        encoding="oem",
        check=False,
        timeout=30,
    )

    if root == "--dry-run":
        assert result.returncode == 2, result.stdout + result.stderr
        assert "requires a path" in result.stdout
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert root in result.stdout
        assert "Dry run only" in result.stdout


def test_1087_windows_uninstall_answers_new_workspace_prompt_without_accepting_errors(
    tmp_path: Path,
) -> None:
    helper = ROOT / "scripts/installlab/guest/windows/uninstall-confirmation.ps1"
    runner = tmp_path / "questions.ps1"
    runner.write_text(
        "param([string]$Helper)\n. $Helper\n"
        "$new = \"Yes | No | Also delete WGSExtract's users workspace?`n"
        'C:\\Users\\lab user\\wgs-extract"\n'
        '$old = "Also delete WGSExtract\'s workspace folder?"\n'
        "[ordered]@{\n"
        " full = (Get-WorkspaceRemovalAnswer $new $true)\n"
        " keep = (Get-WorkspaceRemovalAnswer $new $false)\n"
        " legacy = (Get-WorkspaceRemovalAnswer $old $true)\n"
        " error = (Get-WorkspaceRemovalAnswer 'Some setup files could not be removed.' $true)\n"
        "} | ConvertTo-Json -Compress\n",
        encoding="utf-8",
    )
    result = powershell(runner, str(helper), home=tmp_path / "home")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "full": "Yes",
        "keep": "No",
        "legacy": "Yes",
        "error": None,
    }

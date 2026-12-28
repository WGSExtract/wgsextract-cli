import hashlib
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from wgsextract_cli.core.runtime_discovery import runtime_on_path
from wgsextract_cli.core.windows_arm64 import windows_native_machine

ROOT = Path(__file__).resolve().parents[1]
POWERSHELL = runtime_on_path("pwsh", "powershell.exe")
pytestmark = pytest.mark.skipif(not POWERSHELL, reason="PowerShell is unavailable")
_SHARED_XDG_CACHE: Path | None = None


@pytest.fixture(scope="module", autouse=True)
def _pwsh_xdg_cache(tmp_path_factory: pytest.TempPathFactory) -> None:
    global _SHARED_XDG_CACHE
    _SHARED_XDG_CACHE = tmp_path_factory.mktemp("pwsh-xdg-cache")


def powershell(
    script: Path,
    *args: str,
    home: Path,
    env: dict[str, str] | None = None,
    shell: str | None = None,
) -> subprocess.CompletedProcess[str]:
    home.mkdir(parents=True, exist_ok=True)
    xdg_cache = _SHARED_XDG_CACHE or (home / "cache")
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
            "XDG_CACHE_HOME": str(xdg_cache),
            "POWERSHELL_TELEMETRY_OPTOUT": "1",
            **(env or {}),
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=30,
    )


def _batch_remove_workspace_configs(root: Path, cases: list[tuple[Path, bool]]) -> None:
    request = root / "cases.json"
    request.write_text(
        json.dumps(
            [{"workspace": str(path), "remove": remove} for path, remove in cases]
        ),
        encoding="utf-8",
    )
    runner = root / "workspace_cleanup.ps1"
    runner.write_text(
        "param([string]$Helper, [string]$Request)\n"
        "$ErrorActionPreference = 'Stop'\n"
        "foreach ($Case in (Get-Content -LiteralPath $Request -Raw | ConvertFrom-Json)) {\n"
        "  $LASTEXITCODE = 0\n"
        "  & $Helper -Workspace $Case.workspace -RemoveConfig:$($Case.remove)\n"
        "  if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }\n"
        "}\n",
        encoding="utf-8",
    )
    result = powershell(
        runner,
        str(ROOT / "scripts/remove_users_workspace_config.ps1"),
        str(request),
        home=root / "home",
    )
    assert result.returncode == 0, result.stderr


@pytest.fixture(scope="module")
def _cleaned_owned_workspaces(
    tmp_path_factory: pytest.TempPathFactory,
) -> dict[tuple[bool, bool], Path]:
    root = tmp_path_factory.mktemp("owned-workspaces")
    workspaces = {}
    for remove in (False, True):
        for data in (False, True):
            workspace = root / f"lab user {remove} {data}" / "wgs-extract"
            workspace.mkdir(parents=True)
            (workspace / "config.toml").write_text(
                "cpu_threads = 2\n", encoding="utf-8"
            )
            (workspace / ".users-workspace").write_text(
                "WGS Extract users workspace\n", encoding="utf-8"
            )
            if data:
                sample = workspace / "mygenomes" / "sample.bam"
                sample.parent.mkdir()
                sample.write_bytes(b"keep")
            workspaces[remove, data] = workspace
    _batch_remove_workspace_configs(
        root, [(path, remove) for (remove, _), path in workspaces.items()]
    )
    return workspaces


@pytest.mark.parametrize("remove", [False, True])
@pytest.mark.parametrize("data", [False, True])
def test_1087_windows_full_removal_cleans_owned_config_but_preserves_data(
    _cleaned_owned_workspaces: dict[tuple[bool, bool], Path], remove: bool, data: bool
) -> None:
    workspace = _cleaned_owned_workspaces[remove, data]
    config = workspace / "config.toml"
    marker = workspace / ".users-workspace"
    sample = workspace / "mygenomes" / "sample.bam"

    assert config.exists() is not remove
    if data:
        assert sample.read_bytes() == b"keep"
        assert marker.is_file()
    elif remove:
        assert not workspace.exists()
    else:
        assert marker.is_file()


_UNOWNED_MARKERS = (None, "", "Not a WGS workspace\n", "wgs extract users workspace\n")


@pytest.fixture(scope="module")
def _cleaned_unowned_workspaces(
    tmp_path_factory: pytest.TempPathFactory,
) -> dict[str | None, Path]:
    root = tmp_path_factory.mktemp("unowned-workspaces")
    workspaces = {}
    for i, marker in enumerate(_UNOWNED_MARKERS):
        workspace = root / f"unmarked-{i}"
        workspace.mkdir()
        (workspace / "config.toml").write_text("unrelated = true\n", encoding="utf-8")
        if marker is not None:
            (workspace / ".users-workspace").write_text(marker, encoding="utf-8")
        workspaces[marker] = workspace
    _batch_remove_workspace_configs(
        root, [(path, True) for path in workspaces.values()]
    )
    return workspaces


@pytest.mark.parametrize("marker", _UNOWNED_MARKERS)
def test_1087_windows_uninstall_keeps_unmarked_workspace_config(
    _cleaned_unowned_workspaces: dict[str | None, Path], marker: str | None
) -> None:
    config = _cleaned_unowned_workspaces[marker] / "config.toml"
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
    shared_cache = home / ".cache" / "wgsextract"
    model = shared_cache / "dorado-models" / "model"
    model.mkdir(parents=True)
    use = shared_cache / "installs" / "key" / "dorado-models" / "model"
    use.parent.mkdir(parents=True)
    use.touch()
    (use.parents[1] / "install-root").write_text(f"{install}\n", encoding="utf-8")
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
            "XDG_CACHE_HOME": "",
        },
        capture_output=True,
        text=True,
        encoding="oem",
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert not shared_cache.exists()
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
    shell = runtime_on_path(shell_name)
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

    layout_file = project / "tmp/.wgse-windows-install.json"
    step1 = tmp_path / "step1.json"
    step2 = tmp_path / "step2.json"
    step3 = tmp_path / "step3.json"
    # Run the four layout-helper actions in one shell invocation to avoid 4 cold
    # PowerShell startups per scenario while verifying every intermediate layout.
    runner = tmp_path / "ownership_roundtrip.ps1"
    runner.write_text(
        "param(\n"
        "  [string]$Helper, [string]$Project, [string]$LayoutFile,\n"
        "  [string]$Step1, [string]$Step2, [string]$Step3,\n"
        "  [string]$PixiBin, [string]$Pixi, [string]$EnvsDir,\n"
        "  [string]$OtherTool, [string]$RattlerUvCache,\n"
        "  [int]$SharedBin, [int]$PreexistingHome, [int]$Retry\n"
        ")\n"
        "$ErrorActionPreference = 'Stop'\n"
        "& $Helper -Action Record -Root $Project\n"
        "Copy-Item -LiteralPath $LayoutFile -Destination $Step1\n"
        "New-Item -ItemType Directory -Path $PixiBin -Force | Out-Null\n"
        "[IO.File]::WriteAllBytes($Pixi, [Text.Encoding]::ASCII.GetBytes('pixi'))\n"
        "New-Item -ItemType Directory -Path $EnvsDir -Force | Out-Null\n"
        "if ($SharedBin -ne 0) {\n"
        "  [IO.File]::WriteAllBytes($OtherTool, [Text.Encoding]::ASCII.GetBytes('keep'))\n"
        "} else {\n"
        "  New-Item -ItemType Directory -Path $RattlerUvCache -Force | Out-Null\n"
        "}\n"
        "# Exercise recording a PATH entry only when removal cannot touch the host registry.\n"
        "if ($PreexistingHome -ne 0) {\n"
        "  & $Helper -Action RecordPixi -Root $Project -Path $Pixi -PathEntryAdded\n"
        "} else {\n"
        "  & $Helper -Action RecordPixi -Root $Project -Path $Pixi\n"
        "}\n"
        "Copy-Item -LiteralPath $LayoutFile -Destination $Step2\n"
        "& $Helper -Action Record -Root $Project\n"
        "Copy-Item -LiteralPath $LayoutFile -Destination $Step3\n"
        "if ($Retry -ne 0) {\n"
        "  Remove-Item -LiteralPath $Pixi\n"
        "}\n"
        "& $Helper -Action RemovePixi -Root $Project\n",
        encoding="utf-8",
    )
    result = powershell(
        runner,
        str(helper),
        str(project),
        str(layout_file),
        str(step1),
        str(step2),
        str(step3),
        str(pixi_bin),
        str(pixi),
        str(pixi_bin.parent / "envs"),
        str(other_tool),
        str(home / "Local/rattler/cache/uv-cache"),
        "1" if shared_bin else "0",
        "1" if preexisting_home else "0",
        "1" if scenario == "retry" else "0",
        home=home,
        env=env,
        shell=shell,
    )
    assert result.returncode == 0, result.stderr
    recorded = json.loads(step1.read_text(encoding="utf-8-sig"))
    assert recorded["newPixiHome"] is not preexisting_home
    installed = json.loads(step2.read_text(encoding="utf-8-sig"))
    assert installed["ownedPixi"] == str(pixi)
    assert installed["ownsPixiHome"] is not preexisting_home
    reloaded = json.loads(step3.read_text(encoding="utf-8-sig"))
    assert reloaded["ownedPixi"] == str(pixi)
    assert reloaded["ownsPixiHome"] is not preexisting_home
    assert reloaded["ownedPixiPathEntry"] is preexisting_home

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
    manifest = root / "pixi.toml"
    manifest.touch()

    for name, owner in [
        ("wgsextract-123", manifest),
        ("other-456", tmp_path / "other/pixi.toml"),
    ]:
        metadata = envs / name / "envs/default/conda-meta"
        metadata.mkdir(parents=True)
        (metadata / "pixi").write_text(
            json.dumps({"manifest_path": str(owner)}), encoding="utf-8"
        )
    other_cache_env = cache / "pkgs/other-project/envs/default/conda-meta"
    runner = tmp_path / "custom_pixi_paths.ps1"
    runner.write_text(
        "param(\n"
        "  [string]$Helper, [string]$Root, [string]$Cache, [string]$Envs,\n"
        "  [string]$OtherCacheEnv, [int]$AnotherEnv, [int]$KeepCache\n"
        ")\n"
        "$ErrorActionPreference = 'Stop'\n"
        "$env:PIXI_CACHE_DIR = $Cache\n"
        "$env:PIXI_PROJECT_ENVIRONMENT_DIR = $Envs\n"
        "& $Helper -Action Record -Root $Root\n"
        "Remove-Item Env:PIXI_CACHE_DIR -ErrorAction SilentlyContinue\n"
        "Remove-Item Env:PIXI_PROJECT_ENVIRONMENT_DIR -ErrorAction SilentlyContinue\n"
        "New-Item -ItemType Directory -Path (Join-Path $Cache 'pkgs') -Force | Out-Null\n"
        "if ($AnotherEnv -ne 0) {\n"
        "  New-Item -ItemType Directory -Path $OtherCacheEnv -Force | Out-Null\n"
        "}\n"
        "if ($KeepCache -ne 0) {\n"
        "  & $Helper -Action RemoveProject -Root $Root -KeepCache\n"
        "} else {\n"
        "  & $Helper -Action RemoveProject -Root $Root\n"
        "}\n",
        encoding="utf-8",
    )
    result = powershell(
        runner,
        str(helper),
        str(root),
        str(cache),
        str(envs),
        str(other_cache_env),
        "1" if cache_data == "another-environment" else "0",
        "1" if cache_data == "nested-kept-cache" else "0",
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
    staged_link = tmp_path / "staged-cache-link"
    try:
        staged_link.symlink_to(shared, target_is_directory=True)
    except OSError:
        pytest.skip("directory links unavailable")

    runner = tmp_path / "replaced_cache_link.ps1"
    runner.write_text(
        "param(\n"
        "  [string]$Helper, [string]$Root, [string]$Cache, [string]$Envs,\n"
        "  [string]$StagedLink, [int]$Protected\n"
        ")\n"
        "$ErrorActionPreference = 'Stop'\n"
        "$env:PIXI_CACHE_DIR = $Cache\n"
        "$env:PIXI_PROJECT_ENVIRONMENT_DIR = $Envs\n"
        "& $Helper -Action Record -Root $Root\n"
        "Remove-Item Env:PIXI_CACHE_DIR -ErrorAction SilentlyContinue\n"
        "Remove-Item Env:PIXI_PROJECT_ENVIRONMENT_DIR -ErrorAction SilentlyContinue\n"
        "[IO.Directory]::Move($StagedLink, $Cache)\n"
        "if ($Protected -ne 0) {\n"
        "  $env:LOCALAPPDATA = $Cache\n"
        "}\n"
        "& $Helper -Action RemoveProject -Root $Root\n",
        encoding="utf-8",
    )
    result = powershell(
        runner,
        str(helper),
        str(root),
        str(cache),
        str(tmp_path / "envs"),
        str(staged_link),
        "1" if protected else "0",
        home=home,
    )

    assert result.returncode != 0
    assert (root / "tmp/.wgse-windows-install.json").is_file()
    assert cache.is_symlink()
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
@pytest.mark.skipif(
    windows_native_machine() == 0xAA64,
    reason="native ARM64 installer refuses before archive bootstrap",
)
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


def test_2787_windows_install_and_uninstall_manage_user_launcher(
    tmp_path: Path,
) -> None:
    installer = (ROOT / "install_windows.bat").read_text(encoding="utf-8")
    uninstaller = (ROOT / "uninstall_windows.bat").read_text(encoding="utf-8")
    assert "wgsextract.cmd" in installer
    assert "--manifest-path" in installer
    assert ".\\wgsextract.cmd --help" in installer
    assert 'if exist "!SCRIPT_DIR!wgsextract.cmd"' in uninstaller
    assert 'del /q "!TARGET_PATH!"' in uninstaller

    launcher_lines = [
        line.strip()
        for line in installer.splitlines()
        if "wgsextract.cmd" in line and "-Command" in line
    ]
    assert len(launcher_lines) == 1
    cmd_marker = '-Command "'
    idx = launcher_lines[0].index(cmd_marker)
    raw_ps_command = launcher_lines[0][idx + len(cmd_marker) : -1]
    # cmd.exe Phase 1 expands every unescaped single % at install time.
    # Every % in the launcher-writing command must be doubled (%%).
    assert '"' not in raw_ps_command
    assert "%" not in raw_ps_command.replace("%%", "")

    # Simulate cmd.exe Phase-1 batch unescaping (%% -> %) and execute via PowerShell.
    cmd_unescaped_ps = raw_ps_command.replace("%%", "%")
    result = subprocess.run(
        [
            str(POWERSHELL),
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            cmd_unescaped_ps,
        ],
        env={**os.environ, "SCRIPT_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    generated_bytes = (tmp_path / "wgsextract.cmd").read_bytes()
    assert b"\r\n" in generated_bytes
    assert generated_bytes.decode("utf-8").splitlines() == [
        "@echo off",
        "setlocal DisableDelayedExpansion",
        'set "WGSE_DIR=%~dp0"',
        'if not defined PIXI_CACHE_DIR set "PIXI_CACHE_DIR=%WGSE_DIR%tmp\\pixi-cache\\windows"',
        'set "WGSE_PIXI_PATH=%USERPROFILE%\\.pixi\\bin"',
        'if defined PIXI_HOME set "WGSE_PIXI_PATH=%PIXI_HOME%\\bin;%USERPROFILE%\\.pixi\\bin"',
        'set "PATH=%WGSE_PIXI_PATH%;%PATH%"',
        'pixi run --no-install --frozen --environment default --manifest-path "%WGSE_DIR%pixi.toml" wgsextract %*',
    ]


def test_desktop_msys2_retry_removes_owned_start_menu_without_root(tmp_path):
    scripts = ROOT / "gui/examples/WGSExtract/scripts/windows"
    source = (scripts / "uninstall-wgsextract.ps1").read_text()
    functions = source.split("# Without the manifest nothing says what to remove", 1)[0]
    functions = functions.replace(
        "$scriptDir = Split-Path -Parent $PSCommandPath", f"$scriptDir = '{scripts}'"
    )
    harness = tmp_path / "retry.ps1"
    harness.write_text(
        functions
        + r"""
$id = '0123456789abcdef0123456789abcdef'
$menu = Get-WGSExtractMsys2StartMenu
[IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($menu)) | Out-Null
New-SetupDirectory $menu $id | Out-Null
Invoke-Msys2Uninstall -Root (Join-Path $env:LOCALAPPDATA 'missing-msys2') -InstallId $id
if (Test-Path -LiteralPath $menu) { throw 'Owned Start Menu directory survived retry' }
"""
    )
    result = powershell(harness, home=tmp_path / "home")
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(os.name != "nt", reason="Native Windows uninstall entry point")
@pytest.mark.parametrize("owned", [True, False], ids=["owned", "other-install"])
@pytest.mark.parametrize(
    "root_present",
    [False, True, "dangling"],
    ids=["absent-root", "unowned-root", "dangling-root"],
)
def test_desktop_msys2_manifest_retry_checks_start_menu_owner(
    tmp_path, owned, root_present
):
    scripts = ROOT / "gui/examples/WGSExtract/scripts/windows"
    source = (scripts / "uninstall-wgsextract.ps1").read_text(encoding="utf-8")
    functions = source.split("foreach ($runtime in $runtimes) {", 1)[0]
    functions = functions.replace(
        "$scriptDir = Split-Path -Parent $PSCommandPath", f"$scriptDir = '{scripts}'"
    )
    harness = tmp_path / "manifest-retry.ps1"
    harness.write_text(
        functions
        + r"""
$id = '0123456789abcdef0123456789abcdef'
$menu = Get-WGSExtractMsys2StartMenu
[IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($menu)) | Out-Null
$owner = if ($env:WGSE_TEST_MENU_OWNED -eq '1') { $id } else { 'fedcba9876543210fedcba9876543210' }
New-SetupDirectory $menu $owner | Out-Null
$runtime = Join-Path $env:LOCALAPPDATA 'test-runtime'
[IO.Directory]::CreateDirectory($runtime) | Out-Null
[IO.File]::WriteAllText((Join-Path $runtime '.wgsextract-install-id'), $id)
$manifest = Join-Path $runtime 'install-manifest.json'
$rootPresent = $env:WGSE_TEST_ROOT_PRESENT -ne '0'
if ($env:WGSE_TEST_ROOT_PRESENT -eq 'dangling') {
    $target = Join-Path $env:LOCALAPPDATA 'junction-target'
    [IO.Directory]::CreateDirectory($target) | Out-Null
    New-Item -ItemType Junction -Path (Get-WGSExtractMsys2Root) -Target $target | Out-Null
    [IO.Directory]::Delete($target)
} elseif ($rootPresent) {
    [IO.Directory]::CreateDirectory((Get-WGSExtractMsys2Root)) | Out-Null
}
@{ installId = $id; items = @(@{ type = 'msys2Install'; root = (Get-WGSExtractMsys2Root) }) } |
    ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $manifest -Encoding UTF8
Invoke-ManifestItems -ManifestPath $manifest
$shouldRemove = -not $rootPresent -and $env:WGSE_TEST_MENU_OWNED -eq '1'
if ((Test-Path -LiteralPath $menu) -eq $shouldRemove) {
    throw 'Manifest retry did not respect the Start Menu ownership marker'
}
if (-not $rootPresent -and $script:incomplete) { throw 'Missing root kept uninstall incomplete' }
""",
        encoding="utf-8",
    )
    result = powershell(
        harness,
        home=tmp_path / "home",
        env={
            "WGSE_TEST_MENU_OWNED": "1" if owned else "0",
            "WGSE_TEST_ROOT_PRESENT": "dangling"
            if root_present == "dangling"
            else "1"
            if root_present
            else "0",
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr

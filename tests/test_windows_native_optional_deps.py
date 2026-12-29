import functools
import hashlib
import io
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

import pytest

from tests.htslib_helpers import needs_tools
from tests.http_server import serving
from tests.test_alignment_commands import _programs, _samtools, _short_reads
from wgsextract_cli import api
from wgsextract_cli.core.process_registry import proc_registry
from wgsextract_cli.core.runtime_discovery import runtime_on_path

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

ROOT = Path(__file__).resolve().parents[1]


def _pixi_feature_deps(feature: str, platform: str) -> dict[str, object]:
    """Conda deps a Pixi feature declares for a platform (feature-wide + targets)."""
    manifest = tomllib.loads((ROOT / "pixi.toml").read_text(encoding="utf-8"))
    table = manifest["feature"][feature]
    selectors = {platform, "unix" if not platform.startswith("win") else "win"}
    deps = dict(table.get("dependencies", {}))
    for selector, target in table.get("target", {}).items():
        if selector in selectors:
            deps.update(target.get("dependencies", {}))
    return deps


def test_pixi_declares_native_windows_optional_tools() -> None:
    assert "gatk4" in _pixi_feature_deps("gatk", "win-64")
    bio_tools = _pixi_feature_deps("bio-tools", "win-64")
    assert {"fastqc", "haplogrep3", "haplocheck"} <= set(bio_tools)


@needs_tools("bwa", "samtools", "samblaster")
@pytest.mark.skipif(sys.platform != "win32", reason="Windows App Control fallback")
def test_1356_blocked_samblaster_uses_samtools_markdup(tmp_path, monkeypatch):
    reads = _short_reads(tmp_path)
    real_spawn = proc_registry.spawn

    def launch(key, command, *args, **kwargs):
        if Path(command[0]).stem.lower() == "samblaster":
            raise OSError(
                0, "An Application Control policy has blocked this file", None, 4551
            )
        return real_spawn(key, command, *args, **kwargs)

    # Not subprocess.Popen: modules first imported during the run subscript it
    # (subprocess.Popen[str]), which a replacement function can't take.
    monkeypatch.setattr(proc_registry, "spawn", launch)
    out = tmp_path / "aligned"
    api.reads.align(
        api.ReadsAlignParams(
            r1=reads.r1,
            r2=reads.r2,
            ref=reads.ref,
            outdir=out,
            threads=2,
            memory="64M",
            aligner="bwa",
        )
    )
    (bam,) = out.glob("*_aligned.bam")
    assert Path(f"{bam}.bai").is_file()
    assert any("CL:samtools markdup" in line for line in _programs(str(bam)))
    assert _samtools("view", "-c", str(bam)).strip() == "280"
    assert _samtools("view", "-c", "-f", "1024", str(bam)).strip() == "40"


LEGACY_INSTALLER_FLAGS = (
    "--skip-msys2-install",
    "--skip-pacman-setup",
    "--skip-package-install",
    "--force-bwa-build",
    "--skip-fastp-download",
)
LEGACY_INSTALLER_OPTIONS = ("--msys2-root", "--bwa-binary-url", "--fastp-binary-sha256")


def test_windows_installer_only_needs_pixi() -> None:
    installer = (ROOT / "install_windows.bat").read_text(encoding="utf-8")
    prereqs = (ROOT / "scripts" / "bootstrap_windows_prereqs.ps1").read_text(
        encoding="utf-8"
    )
    # Tools come from the Pixi environment: no MSYS2, no runtime setting.
    for retired in (
        "setup_pacman_runtime",
        "pacman.exe",
        "tool_runtime",
        "save_config",
    ):
        assert retired not in installer
    assert "msys2" not in prereqs.lower()
    assert (
        'pixi run --environment default --manifest-path "%SCRIPT_DIR%pixi.toml" deps-check'
        in installer
    )


def _test_conda(message: str) -> bytes:
    def tar_zst(files: dict[str, str]) -> bytes:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as archive:
            for name, text in files.items():
                data = text.encode()
                member = tarfile.TarInfo(name)
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
        data = buf.getvalue()
        # A single raw Zstandard block keeps the synthetic package dependency-free.
        return (
            b"\x28\xb5\x2f\xfd\xa0"
            + len(data).to_bytes(4, "little")
            + ((len(data) << 3) | 1).to_bytes(3, "little")
            + data
        )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("metadata.json", '{"conda_pkg_format_version": 2}')
        archive.writestr(
            "info-bcftools-1.0-wgse_0.tar.zst",
            tar_zst(
                {
                    "info/index.json": (
                        '{"name":"bcftools","version":"1.0","build":"wgse_0",'
                        '"build_number":0,"subdir":"noarch","depends":[]}'
                    ),
                    "info/paths.json": json.dumps(
                        {
                            "paths_version": 1,
                            "paths": [
                                {
                                    "_path": "payload.txt",
                                    "path_type": "hardlink",
                                    "sha256": hashlib.sha256(
                                        message.encode()
                                    ).hexdigest(),
                                    "size_in_bytes": len(message),
                                },
                            ],
                        }
                    ),
                }
            ),
        )
        archive.writestr(
            "pkg-bcftools-1.0-wgse_0.tar.zst", tar_zst({"payload.txt": message})
        )
    return buf.getvalue()


@functools.cache
def _pixi_host_platform(pixi: str) -> str:
    with tempfile.TemporaryDirectory() as cache_root:
        env = {
            **os.environ,
            "PIXI_CACHE_DIR": str(Path(cache_root) / "cache"),
            "PIXI_NO_CONFIG": "true",
        }
        env.pop("PIXI_WORKSPACE_MANIFEST", None)
        info = subprocess.check_output(
            [pixi, "info", "--json"],
            cwd=cache_root,
            env=env,
            text=True,
            encoding="utf-8",
            timeout=15,
        )
    return str(json.loads(info)["platform"])


@pytest.mark.parametrize(
    "response", ["corrupt_zip", "wrong_digest", "always_wrong", "upgrade_corrupt_zip"]
)
def test_1860_windows_installer_retries_with_the_original_digest(
    tmp_path: Path, response: str
) -> None:
    pwsh = runtime_on_path("powershell" if sys.platform == "win32" else "pwsh")
    pixi = shutil.which("pixi")
    if not pwsh or not pixi:
        pytest.skip("PowerShell and Pixi are required")

    env = {
        **os.environ,
        "PIXI_CACHE_DIR": str(tmp_path / "cache"),
        "PIXI_NO_CONFIG": "true",
    }
    env.pop("PIXI_WORKSPACE_MANIFEST", None)
    host = _pixi_host_platform(pixi)
    filename = "bcftools-1.0-wgse_0.conda"
    trusted = _test_conda("verified package")
    corrupt = b"bad!" + trusted[4:]
    wrong = _test_conda("different package")
    sleeps_log = tmp_path / "sleeps.log"

    def install(url: str, package: bytes) -> subprocess.CompletedProcess[str]:
        digest = hashlib.sha256(package).hexdigest()
        (tmp_path / "pixi.toml").write_text(
            f"""\
[workspace]
channels = []
platforms = ["{host}"]

[dependencies]
bcftools = {{url = "{url}", sha256 = "{digest}"}}

[feature.gatk.dependencies]
bcftools = {{url = "{url}", sha256 = "{digest}"}}

[environments]
gatk = {{features = ["gatk"], no-default-feature = true}}
""",
            encoding="utf-8",
        )
        (tmp_path / "pixi.lock").write_text(
            f"""\
version: 7
platforms:
- name: {host}
environments:
  default:
    channels: []
    packages:
      {host}:
      - conda: {url}
  gatk:
    channels: []
    packages:
      {host}:
      - conda: {url}
packages:
- conda: {url}
  subdir: noarch
  sha256: {digest}
  channel: null
""",
            encoding="utf-8",
        )
        return subprocess.run(
            [
                pwsh,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                # GUI setup's inherited PSModulePath can hide Get-FileHash in PS 5.1.
                # Record retry backoff instead of sleeping real wall time.
                "function Get-FileHash { throw 'Get-FileHash unavailable' }; "
                "function Start-Sleep { param($Seconds, $Milliseconds) "
                "Add-Content -LiteralPath './sleeps.log' -Value \"$Seconds\" }; "
                "& ./windows_pixi_install.ps1; exit $LASTEXITCODE",
            ],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=45,
        )

    envs = tmp_path / ".pixi/envs"
    shutil.copyfile(
        ROOT / "scripts/windows_pixi_install.ps1",
        tmp_path / "windows_pixi_install.ps1",
    )
    old_path, new_path = f"old/{filename}", f"new/{filename}"
    with serving(files={old_path: wrong, new_path: trusted}) as server:

        def transform(_start: int, data: bytes) -> bytes:
            if server.get_paths[-1] == old_path:
                return data
            if server.get_paths.count(new_path) == 1 or response == "always_wrong":
                return corrupt if response.endswith("corrupt_zip") else wrong
            return data

        server.transform_get = transform
        expected_requests = []
        if response == "upgrade_corrupt_zip":
            # A release can re-pin the very same conda filename with a new digest.
            previous = install(server.url_for(old_path), wrong)
            assert previous.returncode == 0, previous.stderr
            assert (envs / "default/payload.txt").read_text(
                encoding="utf-8"
            ) == "different package"
            expected_requests.append(old_path)
        result = install(server.url_for(new_path), trusted)

    recorded_sleeps = (
        sleeps_log.read_text(encoding="utf-8").splitlines()
        if sleeps_log.is_file()
        else []
    )
    if response == "always_wrong":
        assert result.returncode != 0
        assert "hash mismatch" in result.stderr
        assert server.get_paths == [new_path] * 3
        assert recorded_sleeps == ["2", "4"]
        assert not (envs / "default/payload.txt").exists()
    else:
        assert result.returncode == 0, result.stderr
        assert server.get_paths == [*expected_requests, new_path, new_path]
        assert recorded_sleeps == ["2"]
        for environment in ("default", "gatk"):
            assert (envs / environment / "payload.txt").read_text(
                encoding="utf-8"
            ) == "verified package"


def test_pixi_bootstrap_sha256_fails_closed(tmp_path: Path) -> None:
    pwsh = runtime_on_path("pwsh", "powershell")
    if not pwsh:
        pytest.skip("PowerShell is not installed")
    payload = tmp_path / "pixi.exe"
    payload.write_bytes(b"fixture executable")
    bootstrap = (ROOT / "scripts/bootstrap_windows_prereqs.ps1").read_text(
        encoding="utf-8"
    )
    functions = bootstrap.rsplit("\nEnsure-Pixi", 1)[0]
    script = tmp_path / "verify.ps1"
    quoted = str(payload).replace("'", "''")
    digest = hashlib.sha256(payload.read_bytes()).hexdigest()
    cases = [
        (digest, ""),
        ("0" * 64, "SHA-256 mismatch"),
        ("", "requires a trusted SHA-256 digest"),
    ]
    # Windows PowerShell started from PowerShell 7 (the GUI installer) can't
    # load Get-FileHash; the check mustn't depend on it.
    legacy_powershell = Path(pwsh).stem.lower() == "powershell"
    results_path = tmp_path / "results.json"
    results_quoted = str(results_path).replace("'", "''")
    checks = "\n".join(
        f"""\
try {{
    Assert-FileSha256 -Path '{quoted}' -ExpectedSha256 '{expected}' -Label 'Pixi executable'
    $results += [pscustomobject]@{{ ok = $true; error = '' }}
}} catch {{
    $results += [pscustomobject]@{{ ok = $false; error = $_.Exception.Message }}
}}"""
        for expected, _error in cases
    )
    script.write_text(
        functions
        + "\nfunction Get-FileHash { throw 'Get-FileHash unavailable' }"
        + "\n$results = @()"
        + f"\n{checks}"
        + f"\n[IO.File]::WriteAllText('{results_quoted}', (ConvertTo-Json -InputObject @($results) -Compress))\n",
        # Windows PowerShell 5.1 needs a BOM to recognize UTF-8 scripts.
        encoding="utf-8-sig" if legacy_powershell else "utf-8",
    )
    result = subprocess.run(
        [pwsh, "-NoProfile"]
        + (["-ExecutionPolicy", "Bypass"] if legacy_powershell else [])
        + ["-File", str(script)],
        capture_output=True,
        text=True,
        encoding="oem" if legacy_powershell else "utf-8",
    )
    assert result.returncode == 0, result
    outcomes = json.loads(results_path.read_text(encoding="utf-8"))
    assert len(outcomes) == len(cases)
    for outcome, (_expected, error) in zip(outcomes, cases, strict=True):
        assert outcome["ok"] == (not error), outcome
        if error:
            assert error in outcome["error"], outcome


@pytest.mark.skipif(sys.platform != "win32", reason="Windows executables and PATH")
def test_pixi_machine_bootstrap_checks_installed_executable(tmp_path: Path) -> None:
    powershell = runtime_on_path("powershell")
    if not powershell:
        pytest.skip("Windows PowerShell is not installed")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy2(ROOT / "scripts/bootstrap_windows_prereqs.ps1", scripts)
    shutil.copy2(ROOT / "pixi.toml", tmp_path)
    runner = tmp_path / "machine-bootstrap.ps1"
    runner.write_text(
        r"""
$ErrorActionPreference = 'Stop'
$oldBin = Join-Path $PSScriptRoot 'old'
$env:PIXI_HOME = Join-Path $PSScriptRoot 'machine'
$bin = Join-Path $env:PIXI_HOME 'bin'
New-Item -ItemType Directory -Path $oldBin, $bin | Out-Null
$old = Join-Path $oldBin 'pixi.exe'
$payload = Join-Path $PSScriptRoot 'payload.exe'
Add-Type -OutputAssembly $old -OutputType ConsoleApplication -TypeDefinition @'
public class OldPixi {
    public static void Main() { System.Console.WriteLine("pixi 0.1.0"); }
}
'@
Add-Type -OutputAssembly $payload -OutputType ConsoleApplication -TypeDefinition @'
public class InstalledPixi {
    public static void Main() { System.Console.WriteLine("pixi 99.0.0"); }
}
'@
# PS 5.1 can inherit a PS 7 module path without Get-FileHash (#3222).
function Get-FileHash { throw 'Get-FileHash unavailable' }
$sha256 = [System.Security.Cryptography.SHA256]::Create()
try {
    $digest = [System.BitConverter]::ToString(
        $sha256.ComputeHash([System.IO.File]::ReadAllBytes($payload))
    ).Replace('-', '')
} finally {
    $sha256.Dispose()
}
# The install directory already occurs later in PATH, so adding it is a no-op.
# Only this throwaway process sees the fake PATH and PIXI_HOME.
$env:Path = "$oldBin;$bin"
$env:PIXI_VERSION = ''
$env:PROCESSOR_ARCHITECTURE = 'AMD64'
$env:PROCESSOR_ARCHITEW6432 = ''
if ((Get-Command pixi).Source -ne $old) { throw 'Old Pixi must shadow the install' }
& (Join-Path $PSScriptRoot 'scripts\bootstrap_windows_prereqs.ps1') `
    -MachineScope -PixiInstallUrl $payload -PixiInstallSha256 $digest
$installed = Join-Path $bin 'pixi.exe'
if (-not (Test-Path -LiteralPath $installed)) { throw 'Machine Pixi was not installed' }
if ((Get-Command pixi).Source -ne $old) { throw 'PATH precedence changed' }
""",
        encoding="utf-8-sig",
    )
    result = subprocess.run(
        [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(runner)],
        capture_output=True,
        text=True,
        encoding="oem",
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"Pixi installed: {tmp_path / 'machine/bin/pixi.exe'}" in result.stdout
    assert "Pixi found:" not in result.stdout
    assert (tmp_path / "machine/bin/pixi.exe").read_bytes() == (
        tmp_path / "payload.exe"
    ).read_bytes()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows registry")
def test_pixi_user_path_preserves_variables_and_deduplicates(tmp_path) -> None:
    pwsh = runtime_on_path("pwsh", "powershell")
    if not pwsh:
        pytest.skip("PowerShell is not installed")
    bootstrap = (ROOT / "scripts/bootstrap_windows_prereqs.ps1").read_text(
        encoding="utf-8"
    )
    script = tmp_path / "registry-path.ps1"
    script.write_text(
        bootstrap.rsplit("\nEnsure-Pixi", 1)[0]
        + r"""
$name = "Software\\WGSETests\\" + [guid]::NewGuid().ToString()
$key = [Microsoft.Win32.Registry]::CurrentUser.CreateSubKey($name)
try {
    $original = '%USERPROFILE%\\Tools;C:\\custom'
    $key.SetValue('Path', $original, [Microsoft.Win32.RegistryValueKind]::ExpandString)
    Add-PixiToUserPath -Directory 'C:\\pixi\\bin' -Key $key
    Add-PixiToUserPath -Directory 'c:\\PIXI\\bin\\' -Key $key
    $raw = $key.GetValue('Path', '', [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
    if ($raw -ne ('C:\\pixi\\bin;' + $original)) { throw "PATH changed or duplicated: $raw" }
    if ($key.GetValueKind('Path') -ne [Microsoft.Win32.RegistryValueKind]::ExpandString) {
        throw 'PATH lost its expandable registry type'
    }
} finally {
    $key.Dispose()
    [Microsoft.Win32.Registry]::CurrentUser.DeleteSubKeyTree($name)
}
""",
        encoding="utf-8",
    )
    result = subprocess.run(
        [pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr


def test_windows_installer_accepts_the_old_installers_options() -> None:
    # gui-for-cli and older docs still pass these: ignored, not an error.
    installer = (ROOT / "install_windows.bat").read_text(encoding="utf-8")
    switches = installer.split("rem accepted and ignored.", 1)[1].split(":args_done")[0]
    flags, valued = (
        set(part.split(")", 1)[0].split())
        for part in switches.split("for %%O in (")[1:]
    )
    assert set(LEGACY_INSTALLER_FLAGS) <= flags
    # Options with a value skip it too.
    assert set(LEGACY_INSTALLER_OPTIONS) <= valued


def test_windows_uninstaller_keeps_a_users_own_msys2() -> None:
    uninstaller = (ROOT / "uninstall_windows.bat").read_text(encoding="utf-8")
    prerequisites = uninstaller.split('"--remove-prerequisites" (', 1)[1].split(")")[0]
    assert "REMOVE_PIXI=1" in prerequisites
    assert "REMOVE_MSYS2" not in prerequisites
    # Clearing the config drops every old runtime setting.
    for key in ("tool_runtime", "pacman_ucrt64_bin", "runtime_directory"):
        assert key in uninstaller


def test_native_yleaf_requires_no_external_package_or_bundled_data() -> None:
    manifest = tomllib.loads((ROOT / "pixi.toml").read_text(encoding="utf-8"))
    assert "yleaf" not in manifest["feature"]["bio-tools"].get("pypi-dependencies", {})
    lockfile = (ROOT / "pixi.lock").read_text(encoding="utf-8")
    assert "\n  name: yleaf\n" not in lockfile
    package = ROOT / "src/wgsextract_cli/ydna/yleaf_native"
    assert not (package / "data").exists()
    assert (package / "data_manifest.json").is_file()


def test_pixi_vep_runs_natively_on_apple_silicon() -> None:
    # osx-arm64's libdb is an x86_64 binary, so loading DB_File segfaults unless
    # PERL_DL_NONLAZY turns that into a load error BioPerl's AnyDBM_File skips.
    manifest = tomllib.loads((ROOT / "pixi.toml").read_text(encoding="utf-8"))
    vep = manifest["feature"]["vep"]
    assert "osx-arm64" in vep["platforms"]
    assert "ensembl-vep" in _pixi_feature_deps("vep", "osx-arm64")
    activation = vep["target"]["osx-arm64"]["activation"]
    assert activation["env"]["PERL_DL_NONLAZY"] == "1"


@pytest.mark.skipif(
    sys.platform != "darwin" or platform.machine() != "arm64", reason="Apple Silicon"
)
def test_native_vep_starts_on_apple_silicon() -> None:
    pixi = shutil.which("pixi")
    if not pixi:
        pytest.skip("pixi not found")
    manifest = ["--manifest-path", str(ROOT / "pixi.toml")]
    # Pixi's own prefix, which honours its detached-environments setting.
    info = subprocess.run(
        [pixi, "info", *manifest, "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    envs = json.loads(info.stdout)["environments_info"]
    prefix = next(env["prefix"] for env in envs if env["name"] == "vep")
    if not (Path(prefix) / "bin" / "perl").exists():
        pytest.skip("vep Pixi environment not installed")
    result = subprocess.run(
        [pixi, "run", *manifest, "--frozen", "--no-install", "-e", "vep"]
        + ["vep", "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert "ENSEMBL VARIANT EFFECT PREDICTOR" in result.stdout

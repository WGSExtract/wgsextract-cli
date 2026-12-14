"""Regression tests for #766: Pixi drift and indexed benchmark folders."""

import json
import os
import re
import shutil
import subprocess
from collections.abc import Iterator
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest
import tomllib

ROOT = Path(__file__).resolve().parents[1]

_PWSH_HOST_LOOP = r"""
$ErrorActionPreference = "Stop"
while ($null -ne ($line = [Console]::In.ReadLine())) {
    if (-not $line) { continue }
    $req = $line | ConvertFrom-Json
    $origLoc = Get-Location
    $origPath = $env:PATH
    $origProfile = $env:USERPROFILE
    $stdoutLines = [System.Collections.Generic.List[string]]::new()
    $stderrLines = [System.Collections.Generic.List[string]]::new()
    $rc = 0
    try {
        $ErrorActionPreference = "Stop"
        $env:PATH = $req.path
        $global:LASTEXITCODE = 0
        & $req.script 6>&1 | ForEach-Object {
            if ($_ -is [System.Management.Automation.InformationRecord]) {
                $stdoutLines.Add($_.ToString())
            } else {
                $stdoutLines.Add([string]$_)
            }
        }
        if ($global:LASTEXITCODE -and $global:LASTEXITCODE -ne 0) {
            $rc = [int]$global:LASTEXITCODE
        }
    } catch {
        $rc = 1
        $stderrLines.Add(($_ | Out-String))
    } finally {
        foreach ($fn in @("pixi", "git", "just", "gh", "copilot")) {
            Remove-Item -Path "Function:\global:$fn" -ErrorAction SilentlyContinue
        }
        Set-Location -LiteralPath $origLoc.Path
        $env:PATH = $origPath
        $env:USERPROFILE = $origProfile
    }
    $payload = @{
        returncode = $rc
        stdout = ($stdoutLines -join "`n")
        stderr = ($stderrLines -join "`n")
    } | ConvertTo-Json -Compress
    [System.IO.File]::WriteAllText($req.out, $payload, [System.Text.UTF8Encoding]::new($false))
    [Console]::Out.WriteLine("__WGSE_PWSH_DONE__")
    [Console]::Out.Flush()
}
"""


class _PwshRunner:
    """Reuse one PowerShell runtime across dev_setup.ps1 test cases."""

    def __init__(self) -> None:
        self._proc = subprocess.Popen(
            ["pwsh", "-NoProfile", "-NoLogo", "-Command", _PWSH_HOST_LOOP],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )

    def run_file(
        self, script: Path, path: str, result_path: Path
    ) -> subprocess.CompletedProcess[str]:
        assert self._proc.stdin is not None and self._proc.stdout is not None
        request = json.dumps(
            {"script": str(script), "path": path, "out": str(result_path)}
        )
        self._proc.stdin.write(request + "\n")
        self._proc.stdin.flush()
        while True:
            line = self._proc.stdout.readline()
            if not line:
                err = self._proc.stderr.read() if self._proc.stderr else ""
                raise RuntimeError(f"Persistent pwsh host exited unexpectedly: {err}")
            if line.strip() == "__WGSE_PWSH_DONE__":
                break
        data = json.loads(result_path.read_text(encoding="utf-8"))
        return subprocess.CompletedProcess(
            ["pwsh", "-NoProfile", "-File", str(script)],
            int(data["returncode"]),
            str(data["stdout"]),
            str(data["stderr"]),
        )

    def close(self) -> None:
        if self._proc.stdin is not None:
            self._proc.stdin.close()
        try:
            self._proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            self._proc.wait(timeout=5)


@pytest.fixture(scope="module")
def _pwsh_runner() -> Iterator[_PwshRunner | None]:
    if shutil.which("pwsh") is None:
        yield None
        return
    runner = _PwshRunner()
    try:
        yield runner
    finally:
        runner.close()


def test_766_pixi_minimum_matches_ci_pin() -> None:
    manifest = tomllib.loads((ROOT / "pixi.toml").read_text(encoding="utf-8"))
    bootstrap = (ROOT / ".github/actions/setup-pixi/pixi-binary.sh").read_text(
        encoding="utf-8"
    )
    pins = re.findall(r"^version=v(\d+\.\d+\.\d+)$", bootstrap, re.MULTILINE)
    assert pins
    assert manifest["workspace"]["requires-pixi"] == f">={pins[0]}"
    assert len(set(pins)) == 1


@pytest.mark.skipif(os.name == "nt", reason="POSIX setup")
def test_1634_pinned_binary_recovers_from_an_outage_without_trusting_cache(
    tmp_path: Path,
) -> None:
    binary = b"pinned tool binary"
    payload = binary
    requests = 0

    class Download(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            nonlocal requests
            if self.path != "/pixi":
                # Ignore stray local probes of this port (#2379).
                self.send_error(404)
                return
            requests += 1
            if requests == 1:
                self.send_error(504)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    destination = tmp_path / "pixi"
    destination.write_bytes(b"corrupt cached tool")
    helper = ROOT / ".github/actions/setup-pixi/fetch-pinned.sh"
    with ThreadingHTTPServer(("127.0.0.1", 0), Download) as server:
        worker = Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        worker.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/pixi"
            argv = [
                "bash",
                "-ec",
                'source "$1"; fetch_pinned "$2" "$3" "$4"',
                "test-fetch-pinned",
                str(helper),
                url,
                sha256(binary).hexdigest(),
                str(destination),
            ]
            result = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
                timeout=10,
            )
            assert result.returncode == 0, result.stderr
            assert destination.read_bytes() == binary
            assert requests == 2
            result = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
                timeout=10,
            )
            assert result.returncode == 0, result.stderr
            assert requests == 2  # A warm verified executable avoids the network.
            destination.unlink()
            payload = b"unexpected release content"
            result = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
                timeout=10,
            )
            assert result.returncode != 0
            assert "SHA-256 mismatch" in result.stdout
            assert not destination.exists()
        finally:
            server.shutdown()
            worker.join(timeout=5)


@pytest.mark.skipif(os.name == "nt", reason="POSIX setup")
@pytest.mark.parametrize(
    ("version", "accepted"),
    [
        ("0.70.2", False),
        ("0.81.99", False),
        ("0.82.0", True),
        ("0.100.0", True),
        ("1.0.0", True),
    ],
)
def test_766_setup_rejects_old_pixi_before_manifest_loading(
    tmp_path: Path, version: str, accepted: bool
) -> None:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy(ROOT / "scripts/check_pixi_version.sh", scripts)
    shutil.copy(ROOT / "pixi.toml", tmp_path)
    binary = tmp_path / "pixi"
    binary.write_text(f"#!/bin/sh\nprintf 'pixi {version}\\n'\n", encoding="utf-8")
    binary.chmod(0o755)
    result = subprocess.run(
        ["sh", str(scripts / "check_pixi_version.sh")],
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert (result.returncode == 0) is accepted
    if not accepted:
        assert version in result.stderr
        assert "pixi self-update" in result.stderr


@pytest.mark.skipif(os.name == "nt", reason="POSIX setup")
@pytest.mark.parametrize("platform", ["Darwin", "Linux"])
def test_766_setup_excludes_macos_heavy_folders_idempotently(
    tmp_path: Path, platform: str
) -> None:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for script in ("dev_setup.sh", "check_pixi_version.sh"):
        shutil.copy(ROOT / "scripts" / script, scripts)
    shutil.copy(ROOT / "pixi.toml", tmp_path)
    home = tmp_path / "home"
    binaries = home / ".pixi/bin"
    binaries.mkdir(parents=True)
    for name, body in {
        "uname": f"printf '{platform}\\n'",
        "xcode-select": "exit 0",
        "pixi": 'if [ "$1" = "--version" ]; then echo "pixi 0.82.0"; fi',
        "git": 'echo "test identity"',
        "just": 'echo "just 1.0.0"',
        "gh": "exit 0",
        "copilot": "exit 0",
    }.items():
        binary = binaries / name
        binary.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        binary.chmod(0o755)
    for _ in range(2):
        result = subprocess.run(
            ["sh", str(scripts / "dev_setup.sh"), "--skip-tests"],
            env={
                **os.environ,
                "HOME": str(home),
                "PATH": f"{binaries}:{os.environ['PATH']}",
            },
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert "Setup complete" in result.stdout
        for folder in ("out", "scratch", "tmp"):
            assert (tmp_path / folder / ".metadata_never_index").is_file() is (
                platform == "Darwin"
            )


def _run_windows_setup(
    tmp_path: Path,
    version: str,
    path: str | None = None,
    *,
    pwsh_runner: _PwshRunner | None = None,
) -> subprocess.CompletedProcess[str]:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy(ROOT / "scripts/dev_setup.ps1", scripts)
    shutil.copy(ROOT / "pixi.toml", tmp_path)
    (scripts / "bootstrap_windows_prereqs.ps1").write_text(
        "# Installer boundary: already present.\n", encoding="utf-8"
    )
    runner = tmp_path / "run.ps1"
    runner.write_text(
        f"""
function global:pixi {{
    $global:LASTEXITCODE = 0
    if ($args[0] -eq "--version") {{ "pixi {version}" }}
    elseif ($args[0] -eq "install") {{ "Environment installation reached" }}
}}
function global:git {{ $global:LASTEXITCODE = 0; "test identity" }}
function global:just {{ $global:LASTEXITCODE = 0; "just 1.0.0" }}
function global:gh {{ $global:LASTEXITCODE = 0 }}
function global:copilot {{ $global:LASTEXITCODE = 0 }}
$env:USERPROFILE = $PSScriptRoot
& (Join-Path $PSScriptRoot "scripts/dev_setup.ps1") -SkipTests
""",
        encoding="utf-8",
    )
    effective_path = path or os.environ["PATH"]
    if pwsh_runner is not None:
        return pwsh_runner.run_file(runner, effective_path, tmp_path / "pwsh-out.json")
    return subprocess.run(
        ["pwsh", "-NoProfile", "-File", str(runner)],
        env={**os.environ, "PATH": effective_path},
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is not installed")
@pytest.mark.parametrize(
    ("version", "accepted"), [("0.70.2", False), ("0.82.0", True), ("0.100.0", True)]
)
def test_766_windows_setup_checks_pixi_before_installing(
    tmp_path: Path, version: str, accepted: bool, _pwsh_runner: _PwshRunner | None
) -> None:
    result = _run_windows_setup(tmp_path, version, pwsh_runner=_pwsh_runner)
    assert (result.returncode == 0) is accepted, result.stderr
    if accepted:
        assert "Setup complete" in result.stdout
    else:
        assert version in result.stderr
        assert "pixi self-update" in result.stderr
        assert "Environment installation reached" not in result.stdout


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is not installed")
def test_windows_setup_reads_path_with_platform_separator(
    tmp_path: Path, _pwsh_runner: _PwshRunner | None
) -> None:
    """A long POSIX PATH was tested as one directory and failed as too long."""
    just_dir = tmp_path / "just-bin"
    just_dir.mkdir()
    (just_dir / "just.exe").write_text("", encoding="utf-8")
    padding = [str(tmp_path / f"missing-{i:03d}-{'x' * 20}") for i in range(60)]
    path = os.pathsep.join([*padding, str(just_dir), os.environ["PATH"]])
    result = _run_windows_setup(tmp_path, "0.82.0", path, pwsh_runner=_pwsh_runner)
    assert result.returncode == 0, result.stderr
    assert "Setup complete" in result.stdout
    assert "Open a new terminal" not in result.stdout

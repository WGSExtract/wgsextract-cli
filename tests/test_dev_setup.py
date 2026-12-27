"""Regression tests for #766: Pixi drift and indexed benchmark folders."""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

from wgsextract_cli.core.runtime_discovery import require_runtime, runtime_on_path

ROOT = Path(__file__).resolve().parents[1]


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


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell and Pixi fixture")
def test_plain_git_commit_uses_linked_worktree_dev_environment(tmp_path: Path) -> None:
    home = tmp_path / "home with spaces"
    binaries = home / ".pixi/bin"
    binaries.mkdir(parents=True)
    pixi = binaries / "pixi"
    pixi.write_text(
        """#!/bin/sh
for arg do
    case "$arg" in
        --hook-type=*) printf '%s\\n' "${arg#*=}" >> hook-runs.txt ;;
    esac
done
""",
        encoding="utf-8",
    )
    pixi.chmod(0o755)
    env = {
        **os.environ,
        "HOME": str(home),
        "PATH": os.defpath,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    git = shutil.which("git")
    assert git is not None

    def run_git(
        cwd: Path, *args: str, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                git,
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.org",
                *args,
            ],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            check=check,
        )

    primary = tmp_path / "primary"
    primary.mkdir()
    run_git(primary, "init", "-q")
    commit = ("commit", "--allow-empty", "--no-gpg-sign", "-qm", "Probe")
    run_git(primary, *commit)
    hook_dir = primary / ".git/hooks"
    for stage in ("pre-commit", "commit-msg"):
        path = hook_dir / stage
        shutil.copyfile(ROOT / "scripts/run_commit_hook.sh", path)
        path.chmod(0o755)

    worktree = tmp_path / "linked worktree"
    run_git(primary, "worktree", "add", "--detach", str(worktree))
    result = run_git(worktree, *commit, check=False)
    assert result.returncode != 0
    assert "pixi install --locked -e dev" in result.stderr

    (worktree / ".pixi/envs/dev/conda-meta").mkdir(parents=True)
    run_git(worktree, *commit)
    assert (worktree / "hook-runs.txt").read_text(encoding="utf-8").splitlines() == [
        "pre-commit",
        "commit-msg",
    ]
    assert not (primary / "hook-runs.txt").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable fixtures")
def test_3112_hooks_use_local_tools_or_locked_pixi_not_path(tmp_path: Path) -> None:
    root = tmp_path / "worktree with spaces"
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    runner = scripts / "run_pixi_hook.py"
    shutil.copyfile(ROOT / "scripts" / runner.name, runner)
    shutil.copyfile(ROOT / "pixi.toml", root / "pixi.toml")
    other = tmp_path / "other"
    dev = root / ".pixi/envs/dev/bin"
    lint = root / ".pixi/envs/lint/bin"
    for folder in (dev, lint):
        (folder.parent / "conda-meta").mkdir(parents=True)

    def tool(folder: Path, name: str, body: str) -> None:
        folder.mkdir(exist_ok=True)
        path = folder / name
        path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        path.chmod(0o755)

    def run(*args: str, status: int = 0) -> list[str]:
        result = subprocess.run(
            [sys.executable, str(runner), *args],
            env={**os.environ, "PATH": str(other)},
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == status, result.stderr
        return result.stdout.splitlines()

    (root / "pixi.lock").write_text("lock 1\n", encoding="utf-8")
    for name in ("dev", "lint"):
        marker = root / f".pixi/envs/{name}/conda-meta/pixi"
        marker.write_text("environment 1\n", encoding="utf-8")
    tool(other, "ruff", "exit 80")
    tool(other, "pixi", "printf '%s\\n' pixi \"$@\"")
    tool(dev, "python", 'exec ruff "$@"')
    args = ["python", "scripts/check_ruff_modernization.py", "--", "file name.py"]
    fallback = ["pixi", "run", "--locked", "-e"]
    assert run("dev", *args) == [*fallback, "dev", "-x", *args]
    tool(dev, "ruff", """printf '%s\\n' local "$@"; exit 7""")
    assert run("dev", *args, status=7) == ["local", *args[1:]]
    assert run("dev", "ruff", "format", "file name.py", status=7) == [
        "local",
        "format",
        "file name.py",
    ]
    assert run("lint", "zizmor") == [*fallback, "lint", "zizmor"]
    tool(lint, "zizmor", "printf '%s\\n' zizmor \"$@\"")
    manifest = tomllib.loads((root / "pixi.toml").read_text(encoding="utf-8"))
    tasks = manifest["feature"]["lint"]["tasks"]
    assert run("lint", "zizmor") == shlex.split(tasks["zizmor"])
    # Pixi checks the environment again once the lock or the environment changes.
    for changed in (root / "pixi.lock", root / ".pixi/envs/dev/conda-meta/pixi"):
        changed.write_text("changed\n", encoding="utf-8")
        tool(other, "pixi", "exit 9")
        assert run("dev", "ruff", "check", status=9) == []
        tool(other, "pixi", "printf '%s\\n' pixi \"$@\"")
        assert run("dev", "ruff", "check") == [*fallback, "dev", "-x", "ruff", "check"]
        assert run("dev", "ruff", "check", status=7) == ["local", "check"]
    tool(dev, "mypy", "exit 80")
    tool(dev, "python", "printf '%s\\n' python \"$@\"")
    assert run("dev", "typecheck-platforms") == shlex.split(
        tasks["typecheck-platforms"]
    )


def _stage_windows_setup_case(
    case_dir: Path, version: str, path: str | None = None
) -> dict[str, str]:
    scripts = case_dir / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy(ROOT / "scripts/dev_setup.ps1", scripts)
    shutil.copy(ROOT / "pixi.toml", case_dir)
    (scripts / "bootstrap_windows_prereqs.ps1").write_text(
        "# Installer boundary: already present.\n", encoding="utf-8"
    )
    return {
        "root": str(case_dir),
        "version": version,
        "path": path or os.environ["PATH"],
    }


@pytest.fixture(scope="module")
def _windows_setup_runs(
    tmp_path_factory: pytest.TempPathFactory,
) -> dict[str, subprocess.CompletedProcess[str]]:
    if runtime_on_path("pwsh") is None:
        return {}
    root = tmp_path_factory.mktemp("dev-setup-windows")
    cases: dict[str, dict[str, str]] = {}
    for version in ("0.70.2", "0.82.0", "0.100.0"):
        cases[f"version:{version}"] = _stage_windows_setup_case(
            root / f"v-{version}", version
        )
    long_dir = root / "long-path"
    just_dir = long_dir / "just-bin"
    just_dir.mkdir(parents=True)
    (just_dir / "just.exe").write_text("", encoding="utf-8")
    padding = [str(long_dir / f"missing-{i:03d}-{'x' * 20}") for i in range(60)]
    long_path = os.pathsep.join([*padding, str(just_dir), os.environ["PATH"]])
    cases["long_path"] = _stage_windows_setup_case(
        long_dir / "case", "0.82.0", long_path
    )
    cases_file = root / "cases.json"
    results_file = root / "results.json"
    cases_file.write_text(
        json.dumps([{"key": key, **spec} for key, spec in cases.items()]),
        encoding="utf-8",
    )
    runner = root / "run-batch.ps1"
    runner.write_text(
        """
param([string]$CasesFile, [string]$ResultsFile)
$ErrorActionPreference = "Stop"
$global:MockPixiVersion = ""
function global:pixi {
    $global:LASTEXITCODE = 0
    if ($args[0] -eq "--version") { "pixi $($global:MockPixiVersion)" }
    elseif ($args[0] -eq "install") { "Environment installation reached" }
}
function global:git { $global:LASTEXITCODE = 0; "test identity" }
function global:just { $global:LASTEXITCODE = 0; "just 1.0.0" }
function global:gh { $global:LASTEXITCODE = 0 }
function global:copilot { $global:LASTEXITCODE = 0 }

$cases = Get-Content -LiteralPath $CasesFile -Raw | ConvertFrom-Json
$results = @{}
$origCwd = (Get-Location).Path
$origPath = $env:PATH
$origUserProfile = $env:USERPROFILE
foreach ($case in $cases) {
    $global:MockPixiVersion = $case.version
    $env:USERPROFILE = $case.root
    $env:PATH = $case.path
    $global:LASTEXITCODE = 0
    $rc = 0
    $stdoutList = [System.Collections.Generic.List[string]]::new()
    $stderrText = ""
    try {
        & (Join-Path $case.root "scripts/dev_setup.ps1") -SkipTests 6>&1 | ForEach-Object { $stdoutList.Add("$_") }
        if ($global:LASTEXITCODE -and $global:LASTEXITCODE -ne 0) {
            $rc = [int]$global:LASTEXITCODE
        }
    } catch {
        $rc = 1
        $stderrText = ($_ | Out-String)
    } finally {
        Set-Location -LiteralPath $origCwd
        $env:PATH = $origPath
        $env:USERPROFILE = $origUserProfile
    }
    $results[$case.key] = @{
        returncode = $rc
        stdout = ($stdoutList -join "`n")
        stderr = $stderrText
    }
}
[System.IO.File]::WriteAllText(
    $ResultsFile,
    ($results | ConvertTo-Json -Depth 4),
    [System.Text.UTF8Encoding]::new($false)
)
""",
        encoding="utf-8",
    )
    batch = subprocess.run(
        [
            require_runtime("pwsh"),
            "-NoProfile",
            "-File",
            str(runner),
            str(cases_file),
            str(results_file),
        ],
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=60,
    )
    assert batch.returncode == 0, batch.stderr
    raw = json.loads(results_file.read_text(encoding="utf-8"))
    return {
        key: subprocess.CompletedProcess(
            args=["pwsh", "-NoProfile", "-File", str(runner)],
            returncode=int(entry["returncode"]),
            stdout=str(entry["stdout"]),
            stderr=str(entry["stderr"]),
        )
        for key, entry in raw.items()
    }


@pytest.mark.skipif(
    runtime_on_path("pwsh") is None, reason="PowerShell is not installed"
)
@pytest.mark.parametrize(
    ("version", "accepted"), [("0.70.2", False), ("0.82.0", True), ("0.100.0", True)]
)
def test_766_windows_setup_checks_pixi_before_installing(
    _windows_setup_runs: dict[str, subprocess.CompletedProcess[str]],
    version: str,
    accepted: bool,
) -> None:
    result = _windows_setup_runs[f"version:{version}"]
    assert (result.returncode == 0) is accepted, result.stderr
    if accepted:
        assert "Setup complete" in result.stdout
    else:
        assert version in result.stderr
        assert "pixi self-update" in result.stderr
        assert "Environment installation reached" not in result.stdout


@pytest.mark.skipif(
    runtime_on_path("pwsh") is None, reason="PowerShell is not installed"
)
def test_windows_setup_reads_path_with_platform_separator(
    _windows_setup_runs: dict[str, subprocess.CompletedProcess[str]],
) -> None:
    """A long POSIX PATH was tested as one directory and failed as too long."""
    result = _windows_setup_runs["long_path"]
    assert result.returncode == 0, result.stderr
    assert "Setup complete" in result.stdout
    assert "Open a new terminal" not in result.stdout


def test_lint_task_resolves_shared_dependencies_without_environment_selection():
    """The documented `pixi run lint` must not ask which zizmor task to use."""
    result = subprocess.run(
        ["pixi", "run", "--locked", "--no-install", "--dry-run", "lint"],
        cwd=ROOT,
        env={
            key: value
            for key, value in os.environ.items()
            if key not in {"PIXI_ENVIRONMENT_NAME", "PIXI_IN_SHELL"}
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "zizmor" in result.stdout + result.stderr

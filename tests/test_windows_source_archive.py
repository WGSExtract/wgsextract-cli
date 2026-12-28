"""Exercise source ZIP restoration without the host's Archive module."""

import json
import os
import shutil
import subprocess
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.runtime_discovery import require_runtime, runtime_on_path
from wgsextract_cli.core.windows_arm64 import windows_native_machine

ROOT = Path(__file__).resolve().parents[1]
WINDOWS_INSTALLER = ROOT / "install_windows.bat"
GUI_INSTALLER = (
    ROOT / "gui/examples/WGSExtract/scripts/windows/setup-wgsextract-pixi.ps1"
)
SHELLS = [
    shell
    for name in ("powershell", "pwsh")
    if (shell := runtime_on_path(name)) is not None
]
# #1769, #1836: allow headroom over the 63.61 s observed on hosted Windows.
ARCHIVE_INSTALL_TIMEOUT = 128 if os.name == "nt" else 30
_BAD_ARCHIVE_CASES = (
    ("missing-manifest", "pixi.toml"),
    ("missing-package", "src/wgsextract_cli"),
    ("corrupt-zip", "ExtractToDirectory"),
)


def _bootstrap_command() -> str:
    return WINDOWS_INSTALLER.read_text(encoding="utf-8").split(
        "\n:bootstrap_powershell\n", 1
    )[1]


def _bootstrap_env(app: Path, archive: Path, temp_dir: Path) -> dict[str, str]:
    return {
        **os.environ,
        "POWERSHELL_TELEMETRY_OPTOUT": "1",
        "POWERSHELL_UPDATECHECK": "Off",
        "TEMP": str(temp_dir),
        "TMP": str(temp_dir),
        "TMPDIR": str(temp_dir),
        "WGSEXTRACT_ARCHIVE_URL": str(archive),
        "WGSE_BOOTSTRAP_ARCHIVE_URL": str(archive),
        "WGSE_BOOTSTRAP_DIR": str(app),
        "WGSE_REPO_URL": "https://github.com/WGSExtract/wgsextract-cli",
        "WGSE_REQUESTED_REF": "unused",
    }


def _prepare_bad_archive_case(
    case_root: Path, malformed: str
) -> tuple[Path, Path, Path, Path, Path]:
    app = case_root / "installed app"
    if os.name != "nt":
        # #1829: overflow the old path-encoded mutex name without long path components.
        deep = "deep-install-" * 14
        app = case_root / deep / deep / app.name
    previous_stage = app / "tmp/bootstrap"
    previous_stage.mkdir(parents=True)
    sentinel = previous_stage / "keep.txt"
    sentinel.write_text("user data", encoding="utf-8")
    existing_file = app / "existing.txt"
    existing_file.write_text("previous file", encoding="utf-8")
    temp_dir = case_root / "system temp"
    temp_dir.mkdir()
    archive = case_root / "source.zip"
    if malformed != "corrupt-zip":
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr("source/should-not-copy.txt", "partial update")
            bundle.writestr("source/existing.txt", "replacement")
            bundle.writestr("source/pixi.lock", "lock")
            bundle.writestr("source/scripts/bootstrap_windows_prereqs.ps1", "")
            bundle.writestr("source/pyproject.toml", "package manifest")
            if malformed != "missing-manifest":
                bundle.writestr("source/pixi.toml", "manifest")
    else:
        archive.write_text("not a ZIP", encoding="utf-8")
    return app, sentinel, existing_file, temp_dir, archive


def _run_archive_installer(
    command: list[str], env: dict[str, str], *, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            command,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=ARCHIVE_INSTALL_TIMEOUT,
        )
    except subprocess.TimeoutExpired as error:
        pytest.fail(
            f"{error}\nstdout: {error.stdout!r}\nstderr: {error.stderr!r}",
            pytrace=False,
        )


@pytest.fixture(scope="module")
def _posix_bad_archive_results(
    tmp_path_factory: pytest.TempPathFactory,
) -> dict[str, tuple[Path, Path, Path, subprocess.CompletedProcess[str]]] | None:
    """Run all three POSIX malformed-archive cases concurrently via real
    ``pwsh`` subprocesses once per pytest session, shared across xdist workers."""
    if os.name == "nt" or not SHELLS:
        return None
    root = shared_basetemp_cache(tmp_path_factory, "windows-bad-archives") / "cases"
    out_file = root / "results.json"
    sentinel_file = root / "complete"
    script_path = root / "bootstrap.ps1"
    command = [
        SHELLS[0],
        "-NoProfile",
        "-NonInteractive",
        "-File",
        str(script_path),
    ]

    def _case_paths(malformed: str) -> tuple[Path, Path, Path]:
        case_root = root / malformed
        deep = "deep-install-" * 14
        app = case_root / deep / deep / "installed app"
        return app, app / "tmp/bootstrap/keep.txt", app / "existing.txt"

    def _load_results() -> dict[
        str, tuple[Path, Path, Path, subprocess.CompletedProcess[str]]
    ]:
        raw_results = json.loads(out_file.read_text(encoding="utf-8"))
        out: dict[str, tuple[Path, Path, Path, subprocess.CompletedProcess[str]]] = {}
        for malformed, _ in _BAD_ARCHIVE_CASES:
            app, sentinel, existing_file = _case_paths(malformed)
            entry = raw_results[malformed]
            out[malformed] = (
                app,
                sentinel,
                existing_file,
                subprocess.CompletedProcess(
                    command,
                    int(entry["returncode"]),
                    str(entry["stdout"]),
                    str(entry["stderr"]),
                ),
            )
        return out

    if sentinel_file.is_file() and out_file.is_file():
        return _load_results()

    root.parent.mkdir(parents=True, exist_ok=True)
    with build_lock(str(root) + ".lock"):
        if sentinel_file.is_file() and out_file.is_file():
            return _load_results()
        if root.exists():
            shutil.rmtree(root)
        root.mkdir(parents=True)
        script_path.write_text(_bootstrap_command() + "\n", encoding="utf-8")

        def _run_case(malformed: str) -> tuple[str, dict[str, object]]:
            app, _sentinel, _existing, temp_dir, archive = _prepare_bad_archive_case(
                root / malformed, malformed
            )
            result = _run_archive_installer(
                command,
                cwd=app,
                env={
                    **_bootstrap_env(app, archive, temp_dir),
                    "WGSE_ALLOW_NONEMPTY_BOOTSTRAP_DIR": "1",
                },
            )
            return malformed, {
                "returncode": result.returncode,
                "stdout": result.stdout,
                "stderr": result.stderr,
            }

        with ThreadPoolExecutor(max_workers=len(_BAD_ARCHIVE_CASES)) as pool:
            raw_results = dict(
                pool.map(_run_case, [name for name, _ in _BAD_ARCHIVE_CASES])
            )
        out_file.write_text(json.dumps(raw_results), encoding="utf-8")
        sentinel_file.touch()
    return _load_results()


@pytest.mark.parametrize(("malformed", "reason"), _BAD_ARCHIVE_CASES)
def test_1211_windows_bootstrap_rejects_bad_archives_without_touching_user_files(
    tmp_path: Path,
    _posix_bad_archive_results: (
        dict[str, tuple[Path, Path, Path, subprocess.CompletedProcess[str]]] | None
    ),
    malformed: str,
    reason: str,
) -> None:
    if _posix_bad_archive_results is not None:
        app, sentinel, existing_file, result = _posix_bad_archive_results[malformed]
    else:
        app, sentinel, existing_file, temp_dir, archive = _prepare_bad_archive_case(
            tmp_path, malformed
        )
        if os.name == "nt":
            shutil.copyfile(WINDOWS_INSTALLER, app / WINDOWS_INSTALLER.name)
            command = [
                "cmd.exe",
                "/d",
                "/c",
                r".\install_windows.bat",
                "--allow-nonempty-bootstrap-dir",
            ]
            if windows_native_machine() == 0xAA64:
                # Test archive validation independently of the unsupported installer entry point.
                payload = tmp_path / "restore.ps1"
                payload.write_text(_bootstrap_command(), encoding="utf-8")
                command = [
                    require_runtime("pwsh", "powershell.exe"),
                    "-NoProfile",
                    "-File",
                    str(payload),
                ]
        else:
            pytest.skip("No Windows command interpreter or PowerShell available")
        result = _run_archive_installer(
            command,
            cwd=app,
            env={
                **_bootstrap_env(app, archive, temp_dir),
                "WGSE_ALLOW_NONEMPTY_BOOTSTRAP_DIR": "1",
            },
        )
    diagnostic = (
        f"Exit status: {result.returncode}\n"
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
    assert result.returncode > 0, diagnostic
    assert reason in result.stderr, diagnostic
    assert sentinel.read_text(encoding="utf-8") == "user data"
    assert existing_file.read_text(encoding="utf-8") == "previous file"
    assert not (app / "should-not-copy.txt").exists()
    assert not (app / ".wgse-bootstrap").exists()


@pytest.mark.parametrize("shell", SHELLS or [None])
@pytest.mark.parametrize("installer", ["gui", "standalone"])
def test_windows_archive_module_mismatch_does_not_break_install(
    tmp_path: Path, shell: str | None, installer: str
) -> None:
    if shell is None:
        pytest.skip("PowerShell is not installed")
    if installer == "standalone" and os.name != "nt":
        pytest.skip("standalone publication uses Windows file identities")
    archive = tmp_path / "source.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("source/install_windows.bat", "installer")
        bundle.writestr("source/pixi.toml", "manifest")
        bundle.writestr("source/pixi.lock", "lock")
        bundle.writestr("source/scripts/bootstrap_windows_prereqs.ps1", "")
        bundle.writestr("source/pyproject.toml", "package manifest")
        bundle.writestr("source/src/wgsextract_cli/__init__.py", "")
        bundle.writestr("source/folder with spaces/data.txt", "payload")
    app = tmp_path / "installed app"
    temp_dir = tmp_path / "system temp"
    temp_dir.mkdir()
    env = _bootstrap_env(app, archive, temp_dir)
    if installer == "gui":
        # Run the real Setup script and stop at the dependency-install boundary.
        install_dir = tmp_path / "runtime"
        app = install_dir / "app"
        pixi = tmp_path / "pixi.ps1"
        pixi.write_text("exit 1\n", encoding="utf-8")
        env.update(
            TEST_GUI_INSTALLER=str(GUI_INSTALLER),
            WGSEXTRACT_INSTALL_DIR=str(install_dir),
            WGSEXTRACT_GUI_BUNDLE_WORKSPACE=str(tmp_path / "bundle"),
            WGSEXTRACT_MSYS2_ROOT=str(tmp_path / "no-msys2"),
            WGSEXTRACT_PIXI_BASE_DIR=str(tmp_path / "pixi-data"),
            LOCALAPPDATA=str(tmp_path / "local-data"),
            PIXI_HOME=str(tmp_path / "pixi-home"),
            PIXI=str(pixi),
        )
        command = (
            "function Invoke-FixtureInstaller { $global:LASTEXITCODE = 0 }\n"
            "$env:ComSpec = 'Invoke-FixtureInstaller'\n"
            "& $env:TEST_GUI_INSTALLER"
        )
    else:
        command = _bootstrap_command()
        app.mkdir()
        (app / "install_windows.bat").write_text("original bootstrap", encoding="utf-8")
    script = tmp_path / "restore.ps1"
    script.write_text(
        "$ErrorActionPreference = 'Stop'\n"
        "function Expand-Archive { throw 'incompatible Archive module' }\n"
        + command
        + "\n",
        encoding="utf-8",
    )
    result = _run_archive_installer(
        [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        env=env,
    )
    assert result.returncode == 0, result.stderr
    assert (app / "pixi.toml").read_text(encoding="utf-8") == "manifest"
    assert (app / "folder with spaces/data.txt").read_text(
        encoding="utf-8"
    ) == "payload"
    assert (app / "install_windows.bat").read_text(encoding="utf-8") == (
        "installer" if installer == "gui" else "original bootstrap"
    )
    assert not (app / ".wgse-bootstrap").exists()
    assert not list(temp_dir.glob("wgse-bootstrap-*"))


@pytest.mark.parametrize("shell", SHELLS or [None])
@pytest.mark.parametrize("matches", [True, False])
def test_source_archive_digest_does_not_need_powershell_hash_module(
    tmp_path: Path, shell: str | None, matches: bool
) -> None:
    if shell is None:
        pytest.skip("PowerShell is not installed")
    import hashlib

    archive = tmp_path / "source.zip"
    archive.write_bytes(b"source archive fixture")
    expected = hashlib.sha256(archive.read_bytes()).hexdigest()
    function = (
        "function Get-Archive"
        + _bootstrap_command()
        .split("function Get-Archive", 1)[1]
        .split("\nfunction Enable-DurablePublication", 1)[0]
    )
    script = tmp_path / "digest.ps1"
    script.write_text(
        "$ErrorActionPreference = 'Stop'\n"
        "function Get-FileHash { throw 'hash module unavailable' }\n"
        + function
        + "\nGet-Archive (Join-Path $env:TEMP 'copy.zip')\n",
        encoding="utf-8",
    )
    result = _run_archive_installer(
        [shell, "-NoProfile", "-File", str(script)],
        env={
            **_bootstrap_env(tmp_path, archive, tmp_path),
            "WGSE_BOOTSTRAP_SHA256": expected.upper() if matches else "0" * 64,
        },
    )
    if matches:
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines()[-1] == expected
    else:
        assert result.returncode != 0
        assert "source archive SHA-256 verification failed" in result.stderr


@pytest.mark.skipif(os.name != "nt", reason="Windows desktop setup")
@pytest.mark.parametrize("response", ["partial-206", "short-200"])
def test_desktop_archive_retries_partial_http_response(tmp_path, response):
    import http.server
    import io
    import threading

    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        for name in (
            "install_windows.bat",
            "pixi.toml",
            "pixi.lock",
            "pyproject.toml",
            "scripts/bootstrap_windows_prereqs.ps1",
            "src/wgsextract_cli/__init__.py",
        ):
            bundle.writestr("source/" + name, "")
    payload = archive.getvalue()
    requests = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            partial = len(requests) == 1
            body = payload[:20] if partial else payload
            self.send_response(206 if partial and response == "partial-206" else 200)
            self.send_header(
                "Content-Length",
                str(len(payload) if partial and response == "short-200" else len(body)),
            )
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            runtime = tmp_path / "runtime"
            pixi = tmp_path / "pixi.ps1"
            pixi.write_text("exit 1\n")
            result = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(GUI_INSTALLER),
                ],
                env={
                    **os.environ,
                    "WGSEXTRACT_ARCHIVE_URL": f"http://127.0.0.1:{server.server_port}/source.zip",
                    "WGSEXTRACT_INSTALL_DIR": str(runtime),
                    "WGSEXTRACT_GUI_BUNDLE_WORKSPACE": str(tmp_path / "bundle"),
                    "WGSEXTRACT_MSYS2_ROOT": str(tmp_path / "no-msys2"),
                    "WGSEXTRACT_PIXI_BASE_DIR": str(tmp_path / "pixi-data"),
                    "LOCALAPPDATA": str(tmp_path / "local"),
                    "PIXI_HOME": str(tmp_path / "pixi-home"),
                    "PIXI": str(pixi),
                },
                capture_output=True,
                text=True,
                timeout=120,
            )
        finally:
            server.shutdown()
            thread.join()
    assert len(requests) == 2, result.stdout + result.stderr

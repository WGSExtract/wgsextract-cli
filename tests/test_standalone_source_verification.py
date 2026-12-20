import contextlib
import functools
import hashlib
import http.server
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import zipfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.fixture_cache_paths import shared_basetemp_cache
from wgsextract_cli.core.file_lock import build_lock

ROOT = Path(__file__).resolve().parents[1]
WINDOWS = sys.platform == "win32"
TAG = "v999.0.0"


class _ReleaseServer(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_HEAD(self) -> None:
        if self.path == "/releases/latest":
            self.send_response(302)
            self.send_header("Location", f"/releases/tag/{TAG}")
            self.end_headers()
        else:
            super().do_HEAD()

    def do_GET(self) -> None:
        for asset in (
            "wgsextract-cli-source.tar.gz",
            "wgsextract-cli-source.tar.gz.sha256",
            "wgsextract-cli-source.zip",
            "wgsextract-cli-source.zip.sha256",
        ):
            if self.path == f"/releases/download/{TAG}/{asset}":
                self.send_response(302)
                self.send_header("Location", f"/assets/{asset}")
                self.end_headers()
                return
        super().do_GET()


@contextlib.contextmanager
def _serve(directory: Path) -> Iterator[str]:
    handler = functools.partial(_ReleaseServer, directory=str(directory))
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        worker = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}
        )
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            worker.join()


def _windows_command(install: Path, flags: str = "") -> str:
    installer = install / "install_windows.bat"
    return (
        f'cmd.exe /d /s /c ""{installer}" --skip-pixi-install '
        f'--skip-pixi-bootstrap --skip-checks {flags}"'
    )


def _fixture_project(path: Path, env: dict[str, str]) -> None:
    pixi = shutil.which("pixi")
    if pixi is None:
        pytest.skip("standalone source tests require Pixi")
    arch = "arm64" if platform.machine().lower() in {"arm64", "aarch64"} else "64"
    if sys.platform == "linux" and arch == "arm64":
        arch = "aarch64"
    os_name = {"win32": "win", "darwin": "osx"}.get(sys.platform, sys.platform)
    if os_name == "win" and arch != "64":
        pytest.skip("standalone installer does not support Windows ARM64")
    path.mkdir()
    (path / "pixi.toml").write_text(
        f'[workspace]\nname = "installer-fixture"\nchannels = []\n'
        f'platforms = ["{os_name}-{arch}"]\nrequires-pixi = ">=0.82.0"\n'
        '[tasks]\nwgsextract = "echo fixture"\ndeps-check = "echo fixture deps-check"\n',
        encoding="utf-8",
    )
    subprocess.run([pixi, "lock"], cwd=path, env=env, check=True, timeout=30)
    for name in (
        "uninstall.sh",
        "scripts/bootstrap_windows_prereqs.ps1",
        "pyproject.toml",
        "src/wgsextract_cli/__init__.py",
    ):
        dest = path / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, dest)


def _env(tmp_path: Path, install: Path) -> dict[str, str]:
    home = tmp_path / "home"
    home.mkdir()
    return {
        **{
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("PIXI_", "WGSEXTRACT_"))
            and key not in {"PIXI", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"}
        },
        "HOME": str(home),
        "USERPROFILE": str(home),
        "LOCALAPPDATA": str(home / "Local"),
        "PIXI_HOME": str(home / ".pixi"),
        "PIXI_CACHE_DIR": str(tmp_path / "pixi cache"),
        "PIXI_PROJECT_ENVIRONMENT_DIR": str(tmp_path / "pixi environments"),
        "WGSEXTRACT_INSTALL_DIR": str(install),
        "WGSEXTRACT_NO_OPEN": "1",
        "NO_PROXY": "127.0.0.1",
    }


@pytest.fixture(scope="session")
def _cached_source_fixture(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, Path, str]:
    cache_dir = shared_basetemp_cache(
        tmp_path_factory, "standalone_source_verification"
    )
    archive_name = (
        "wgsextract-cli-source.zip" if WINDOWS else "wgsextract-cli-source.tar.gz"
    )
    project = cache_dir / "source"
    archive = cache_dir / archive_name
    digest_file = cache_dir / "archive.sha256"
    marker = cache_dir / "complete"

    if (
        marker.is_file()
        and project.is_dir()
        and archive.is_file()
        and digest_file.is_file()
    ):
        return project, archive, digest_file.read_text(encoding="utf-8").strip()

    cache_dir.mkdir(parents=True, exist_ok=True)
    with build_lock(str(cache_dir / "build.lock")):
        if (
            marker.is_file()
            and project.is_dir()
            and archive.is_file()
            and digest_file.is_file()
        ):
            return project, archive, digest_file.read_text(encoding="utf-8").strip()
        staging = cache_dir / f"staging.{os.getpid()}"
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True)
        try:
            staged_project = staging / "source"
            _fixture_project(staged_project, _env(staging, staging / "install"))
            staged_archive = staging / archive_name
            if WINDOWS:
                with zipfile.ZipFile(staged_archive, "w") as bundle:
                    for path in staged_project.rglob("*"):
                        if path.is_file():
                            bundle.write(
                                path,
                                f"source/{path.relative_to(staged_project).as_posix()}",
                            )
            else:
                with tarfile.open(staged_archive, "w:gz") as bundle:
                    bundle.add(staged_project, arcname="source")
            digest = hashlib.sha256(staged_archive.read_bytes()).hexdigest()
            if project.exists():
                shutil.rmtree(project)
            staged_project.rename(project)
            os.replace(staged_archive, archive)
            digest_tmp = staging / "archive.sha256"
            digest_tmp.write_text(f"{digest}\n", encoding="utf-8")
            os.replace(digest_tmp, digest_file)
            marker.touch()
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
    return project, archive, digest


@pytest.mark.parametrize(
    "checksum", ["match", "mismatch", "malformed", "missing", "explicit"]
)
def test_1753_standalone_verifies_latest_release_without_a_flag(
    tmp_path: Path,
    checksum: str,
    _cached_source_fixture: tuple[Path, Path, str],
) -> None:
    install = tmp_path / "installed app"
    project, cached_archive, digest = _cached_source_fixture
    env = _env(tmp_path, install)
    releases = tmp_path / "repo"
    tag_page = releases / "releases" / "tag" / TAG
    tag_page.parent.mkdir(parents=True)
    tag_page.touch()
    release_dir = releases / "assets"
    release_dir.mkdir(parents=True)
    if WINDOWS:
        install.mkdir()
        shutil.copyfile(ROOT / "install_windows.bat", install / "install_windows.bat")
        command: str | list[str] = _windows_command(install)
        archive = release_dir / "wgsextract-cli-source.zip"
        manifest = install / "pixi.toml"
    else:
        command = ["sh", str(ROOT / "install.sh")]
        archive = release_dir / "wgsextract-cli-source.tar.gz"
        manifest = install / "app" / "pixi.toml"
    shutil.copy2(cached_archive, archive)
    if checksum == "explicit":
        if WINDOWS:
            command = _windows_command(install, f"--archive-sha256 {digest}")
        else:
            command = ["sh", str(ROOT / "install.sh"), "--archive-sha256", digest]
    elif checksum != "missing":
        content = {
            "match": digest,
            "mismatch": "0" * 64,
            "malformed": "not a checksum",
        }[checksum]
        archive.with_name(f"{archive.name}.sha256").write_text(
            f"{content}\n", encoding="utf-8"
        )

    with _serve(releases) as repo:
        result = subprocess.run(
            command,
            cwd=tmp_path,
            env={**env, "WGSEXTRACT_REPO_URL": repo},
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=90,
        )
    if checksum in {"match", "explicit"}:
        assert result.returncode == 0, result.stdout + result.stderr
        assert manifest.read_text(encoding="utf-8") == (
            project / "pixi.toml"
        ).read_text(encoding="utf-8")
    else:
        assert result.returncode != 0, result.stdout
        assert (
            "source SHA-256" in result.stderr
            or "SHA-256 verification failed" in result.stderr
        )
        assert not manifest.exists()
    assert not (install / ".wgse-bootstrap").exists()


@pytest.mark.skipif(not WINDOWS, reason="kills a real Windows batch bootstrap process")
def test_1753_windows_retry_rejects_replaced_files_after_a_kill(
    tmp_path: Path,
    _cached_source_fixture: tuple[Path, Path, str],
) -> None:
    install = tmp_path / "installed app"
    install.mkdir()
    shutil.copyfile(ROOT / "install_windows.bat", install / "install_windows.bat")
    project, _, _ = _cached_source_fixture
    env = _env(tmp_path, install)
    archive = tmp_path / "verified source.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        for path in project.rglob("*"):
            if path.is_file():
                bundle.write(path, f"source/{path.relative_to(project).as_posix()}")
        bundle.writestr("source/00-published.txt", "from verified source")
        bundle.writestr("source/00-directory/child.txt", "from verified source")
        # Fill the output pipe before the installer can publish the manifest.
        for i in range(1500):
            bundle.writestr(f"source/filler-{i:04}.txt", "")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    command = _windows_command(install, f"--archive-sha256 {digest}")
    env["WGSEXTRACT_ARCHIVE_URL"] = str(archive)
    published = install / "00-published.txt"
    log = tmp_path / "interrupted-installer.log"
    with subprocess.Popen(
        command,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
    ) as process:
        ready = threading.Event()
        publisher = None

        def read_to_first_publish() -> None:
            nonlocal publisher
            assert process.stdout is not None
            with log.open("w", encoding="utf-8") as output:
                for line in process.stdout:
                    output.write(line)
                    if match := re.fullmatch(
                        r"Bootstrap PowerShell process ([0-9]+)",
                        line.rstrip(),
                    ):
                        publisher = int(match[1])
                    if line.rstrip() == "Published source: 00-published.txt":
                        break
            ready.set()

        reader = threading.Thread(target=read_to_first_publish, daemon=True)
        reader.start()
        try:
            assert ready.wait(90)
            assert published.exists(), log.read_text(encoding="utf-8")
            assert publisher is not None, log.read_text(encoding="utf-8")
            assert process.poll() is None, log.read_text(encoding="utf-8")
        finally:
            if publisher is not None and process.poll() is None:
                from scripts.safe_kill import safe_kill_pid

                safe_kill_pid(publisher, signal.SIGTERM)
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=15)
            reader.join(15)
    assert not (install / "pixi.toml").exists(), log.read_text(encoding="utf-8")
    archive.unlink()

    def retry(expected: str = digest) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            _windows_command(install, f"--archive-sha256 {expected}"),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=90,
        )

    wrong_digest = retry("0" * 64)
    assert wrong_digest.returncode != 0, wrong_digest.stdout
    assert "does not match the requested SHA-256" in wrong_digest.stderr
    assert not (install / "pixi.toml").exists()

    child = install / "00-directory" / "child.txt"
    child.write_text("user-edited content", encoding="utf-8")
    changed = retry()
    assert changed.returncode != 0, changed.stdout
    assert "was changed" in changed.stderr
    assert child.read_text(encoding="utf-8") == "user-edited content"
    child.write_text("from verified source", encoding="utf-8")

    saved = tmp_path / "original published file"
    published.rename(saved)
    published.write_text("unrelated replacement", encoding="utf-8")
    conflict = retry()
    assert conflict.returncode != 0, conflict.stdout
    assert "was replaced" in conflict.stderr
    assert published.read_text(encoding="utf-8") == "unrelated replacement"
    assert not (install / "pixi.toml").exists()

    published.rename(tmp_path / "saved unrelated replacement")
    saved.rename(published)
    stage = install / ".wgse-bootstrap"
    with (stage / "archive.zip").open("rb"):
        success = retry()
    assert success.returncode == 0, success.stdout + success.stderr
    assert "Resuming interrupted source publication" in success.stdout
    assert (install / "pixi.toml").is_file()
    assert stage.exists(), "Windows open file should defer stage cleanup"

    cache = install / "src" / "wgsextract_cli" / "__pycache__"
    cache.mkdir()
    cleaned = retry()
    assert cleaned.returncode == 0, cleaned.stdout + cleaned.stderr
    assert not stage.exists()
    assert cache.is_dir()

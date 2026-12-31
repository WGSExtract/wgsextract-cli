import hashlib
import io
import os
import shutil
import subprocess
import sys
import tarfile
from functools import cache
from pathlib import Path

import pytest

from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli.core.file_lock import build_lock

ROOT = Path(__file__).resolve().parents[1]
SH = shutil.which("sh")
pytestmark = pytest.mark.skipif(
    SH is None or sys.platform == "win32",
    reason="POSIX installer platform guard",
)


@cache
def _install_script_text() -> str:
    return (ROOT / "install.sh").read_text(encoding="utf-8")


@cache
def _uninstall_script_bytes() -> tuple[bytes, int]:
    path = ROOT / "uninstall.sh"
    return path.read_bytes(), path.stat().st_mode & 0o777


def _source_archive(
    tmp_path_factory: pytest.TempPathFactory,
    dest: Path,
    manifest: str,
    *,
    include_uninstall: bool = True,
) -> Path:
    """Build or reuse an immutable source tarball in the session basetemp cache."""
    manifest_bytes = manifest.encode("utf-8")
    uninstall_bytes, uninstall_mode = (
        _uninstall_script_bytes() if include_uninstall else (b"", 0)
    )
    digest = hashlib.sha256(
        manifest_bytes + (b"\x01" if include_uninstall else b"\x00") + uninstall_bytes
    ).hexdigest()
    cache_dir = shared_basetemp_cache(tmp_path_factory, "install-platform-archives")
    cached = cache_dir / f"{digest}.tar.gz"
    if not cached.is_file():
        cache_dir.mkdir(parents=True, exist_ok=True)
        with build_lock(str(cached) + ".lock"):
            if not cached.is_file():
                staging = cache_dir / f".{digest}.{os.getpid()}.staging.tar.gz"
                try:
                    with tarfile.open(staging, "w:gz", compresslevel=1) as tar:
                        root_info = tarfile.TarInfo("wgsextract-cli")
                        root_info.type = tarfile.DIRTYPE
                        root_info.mode = 0o755
                        tar.addfile(root_info)
                        manifest_info = tarfile.TarInfo("wgsextract-cli/pixi.toml")
                        manifest_info.size = len(manifest_bytes)
                        manifest_info.mode = 0o644
                        tar.addfile(manifest_info, io.BytesIO(manifest_bytes))
                        if include_uninstall:
                            uninstall_info = tarfile.TarInfo(
                                "wgsextract-cli/uninstall.sh"
                            )
                            uninstall_info.size = len(uninstall_bytes)
                            uninstall_info.mode = uninstall_mode
                            tar.addfile(uninstall_info, io.BytesIO(uninstall_bytes))
                    staging.replace(cached)
                except BaseException:
                    staging.unlink(missing_ok=True)
                    raise
    shutil.copy2(cached, dest)
    return dest


@pytest.mark.parametrize(
    ("step", "detached"),
    [
        ("install", False),
        ("deps", False),
        ("deps", True),
        ("concurrent", False),
        ("finalization", False),
        ("layout", False),
    ],
    ids=[
        "install-fails",
        "verification-fails",
        "detached-verification-fails",
        "concurrent-upgrade",
        "finalization-fails",
        "optional-envs-cannot-relocate",
    ],
)
def test_1211_failed_upgrade_keeps_the_previous_app(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    step: str,
    detached: bool,
) -> None:
    archive = _source_archive(
        tmp_path_factory,
        tmp_path / "source.tar.gz",
        '[workspace]\nplatforms = ["linux-64", "linux-aarch64", "osx-arm64", "osx-64"]\n',
    )

    installation = tmp_path / "installation"
    app = installation / "app"
    (app / "reference").mkdir(parents=True)
    (app / "reference/keep.fa").write_text("user reference", encoding="utf-8")
    (app / "pixi.toml").write_text("previous manifest", encoding="utf-8")
    (installation / "wgsextract").write_text("previous launcher", encoding="utf-8")
    (installation / "uninstall.sh").write_text(
        "#!/bin/sh\n# previous uninstaller\n", encoding="utf-8"
    )
    install_record = installation / "install-manifest.json"
    if step == "finalization":
        install_record.mkdir()
        install_record /= "keep"
    install_record.write_text("previous install record", encoding="utf-8")
    local_envs = app / ".pixi/envs"
    envs = tmp_path / "detached/envs" if detached else local_envs
    (envs / "default").mkdir(parents=True)
    (envs / "default/keep").write_text("working environment", encoding="utf-8")
    if detached:
        local_envs.parent.mkdir()
        local_envs.symlink_to(envs, target_is_directory=True)
    if step in {"finalization", "layout"}:
        (local_envs / "gatk").mkdir()
        (local_envs / "gatk/keep").write_text(
            "working optional environment", encoding="utf-8"
        )

    binary = tmp_path / "pixi"
    candidate_detached = tmp_path / "detached/envs" if step == "layout" else envs
    create_env = (
        f'ln -s "{candidate_detached}" .pixi/envs && mkdir -p "{candidate_detached}/default"'
        if detached or step == "layout"
        else "mkdir -p .pixi/envs/default"
    )
    second_log = tmp_path / "second-upgrade.log"
    second_upgrade = ""
    if step == "concurrent":
        other_pixi = tmp_path / "working-pixi"
        other_pixi.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        other_pixi.chmod(0o755)
        second_upgrade = (
            f'  PIXI="{other_pixi}" sh "{ROOT / "install.sh"}" > "{second_log}" 2>&1 '
            f'|| echo "$?" >> "{second_log}"\n'
            "  echo 'injected concurrent failure' >&2; exit 42\n"
        )
    binary.write_text(
        "#!/bin/sh\nset -eu\n"
        'if [ "$1" = install ]; then\n'
        f"  {create_env}\n"
        "  printf partial > .pixi/envs/default/keep\n"
        f"{second_upgrade}"
        f"  [ '{step}' != install ] || {{ echo 'injected install failure' >&2; exit 42; }}\n"
        f'elif [ "$1" = run ] && [ "${{2:-}}" = --environment ] && [ "${{3:-}}" = default ] && [ "${{4:-}}" = --manifest-path ] && [ "${{6:-}}" = deps-check ] && [ \'{step}\' = deps ]; then\n'
        "  echo 'injected deps failure' >&2; exit 42\n"
        "fi\n",
        encoding="utf-8",
    )
    binary.chmod(0o755)
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("WGSEXTRACT_")},
        "HOME": str(tmp_path),
        "PIXI": str(binary),
        "WGSEXTRACT_INSTALL_DIR": str(installation),
        "WGSEXTRACT_ARCHIVE_URL": str(archive),
        "WGSEXTRACT_NO_OPEN": "1",
    }
    if detached or step == "layout":
        env["WGSEXTRACT_PIXI_ENV_DIR"] = str(candidate_detached.parent)
    if detached:
        envs.parent.chmod(0o555)
    try:
        result = subprocess.run(
            [str(SH), str(ROOT / "install.sh")],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
        )
    finally:
        if detached:
            envs.parent.chmod(0o755)

    if step in {"finalization", "layout"}:
        assert result.returncode == 1, result.stderr
        assert (local_envs / "gatk/keep").read_text(
            encoding="utf-8"
        ) == "working optional environment"
        assert (
            "install-manifest.json"
            if step == "finalization"
            else "optional Pixi environments"
        ) in result.stderr
    else:
        assert result.returncode == 42, result.stderr
        assert f"injected {step} failure" in result.stderr
    assert (app / "pixi.toml").read_text(encoding="utf-8") == "previous manifest"
    assert (app / "reference/keep.fa").read_text(encoding="utf-8") == "user reference"
    assert (local_envs / "default/keep").read_text(
        encoding="utf-8"
    ) == "working environment"
    assert (installation / "wgsextract").read_text(
        encoding="utf-8"
    ) == "previous launcher"
    assert "previous uninstaller" in (installation / "uninstall.sh").read_text(
        encoding="utf-8"
    )
    assert install_record.read_text(encoding="utf-8") == "previous install record"
    assert not list(installation.glob(".source-download.*"))
    assert not list(installation.glob(".wgse-launcher.*"))
    assert not (installation / ".app-install-lock").exists()
    if step == "concurrent":
        log = second_log.read_text(encoding="utf-8")
        assert "Could not lock" in log
        assert log.splitlines()[-1] == "1"
    if detached:
        assert list(envs.iterdir()) == [envs / "default"]


@pytest.mark.parametrize("location", ["explicit", "path", "home"])
def test_1138_installer_rejects_old_pixi_before_replacing_existing_app(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, location: str
) -> None:
    archive = _source_archive(
        tmp_path_factory,
        tmp_path / "source.tar.gz",
        '[workspace]\nrequires-pixi = ">=0.82.0"\nplatforms = ["linux-64", "linux-aarch64", "osx-arm64", "osx-64"]\n',
        include_uninstall=False,
    )
    home = tmp_path / "home"
    binary = home / ".pixi/bin/pixi"
    binary.parent.mkdir(parents=True)
    binary.write_text(
        '#!/bin/sh\nif [ "$1" = "--version" ]; then echo "pixi 0.69.0"; else exit 99; fi\n',
        encoding="utf-8",
    )
    binary.chmod(0o755)
    installation = tmp_path / "installation"
    app = installation / "app"
    app.mkdir(parents=True)
    (app / "keep").write_text("existing app", encoding="utf-8")
    env = {
        **{
            key: value
            for key, value in os.environ.items()
            if not key.startswith("WGSEXTRACT_")
        },
        "HOME": str(home),
        "PATH": os.defpath,
        "PIXI": "",
        "WGSEXTRACT_INSTALL_DIR": str(installation),
        "WGSEXTRACT_ARCHIVE_URL": str(archive),
    }
    if location == "explicit":
        env["PIXI"] = str(binary)
    elif location == "path":
        env["PATH"] = str(binary.parent) + os.pathsep + os.defpath
    result = subprocess.run(
        [str(SH), str(ROOT / "install.sh")],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert result.returncode == 1
    assert ">=0.82.0" in result.stderr
    assert "0.69.0" in result.stderr
    assert "self-update" in result.stderr
    assert str(binary) in result.stderr
    assert (app / "keep").read_text(encoding="utf-8") == "existing app"
    assert "0.69.0" in binary.read_text(encoding="utf-8")


@pytest.mark.parametrize("ownership", ["embedded-on-path", "created-user-home"])
def test_installer_updates_owned_old_pixi_in_place(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, ownership: str
) -> None:
    archive = _source_archive(
        tmp_path_factory,
        tmp_path / "source.tar.gz",
        '[workspace]\nrequires-pixi = ">=0.82.0"\nplatforms = ["linux-64", "linux-aarch64", "osx-arm64", "osx-64"]\n',
    )
    home = tmp_path / "home"
    home.mkdir()
    installation = tmp_path / "installation"
    installation.mkdir()
    if ownership == "embedded-on-path":
        binary = installation / ".pixi/bin/pixi"
    else:
        binary = home / ".pixi/bin/pixi"
        (installation / "install-layout.txt").write_text(
            f"created_user_pixi_home\t{home / '.pixi'}\n",
            encoding="utf-8",
        )
    binary.parent.mkdir(parents=True)
    binary.write_text(
        '#!/bin/sh\nif [ "$1" = "--version" ]; then echo "pixi 0.69.0"; else exit 99; fi\n',
        encoding="utf-8",
    )
    binary.chmod(0o755)

    pixi_tarball = tmp_path / "pixi-update.tar.gz"
    updated_script = (
        b'#!/bin/sh\nif [ "$1" = "--version" ]; then echo "pixi 0.82.0"; fi\n'
    )
    with tarfile.open(pixi_tarball, "w:gz", compresslevel=1) as tar:
        info = tarfile.TarInfo("pixi")
        info.size = len(updated_script)
        info.mode = 0o755
        tar.addfile(info, io.BytesIO(updated_script))

    # Supply a fake sha256sum so install_embedded_pixi's pinned checksum passes
    # without weakening verify_pixi_download or touching the network.
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    source_text = _install_script_text()
    checksum_map = {
        line.split(")", 1)[0].strip(): line.split('expected="', 1)[1].split('"', 1)[0]
        for line in source_text.splitlines()
        if 'expected="' in line and ")" in line
    }
    uname_s = subprocess.check_output(["uname", "-s"], text=True).strip()
    uname_m = subprocess.check_output(["uname", "-m"], text=True).strip()
    plat = (
        "apple-darwin"
        if uname_s == "Darwin"
        else ("unknown-linux-gnu" if uname_m == "riscv64" else "unknown-linux-musl")
    )
    arch = (
        "aarch64"
        if uname_m in {"arm64", "aarch64"}
        else ("riscv64gc" if uname_m == "riscv64" else uname_m)
    )
    expected_sha = checksum_map[f"pixi-{arch}-{plat}.tar.gz"]
    fake_sha = fake_bin / "sha256sum"
    fake_sha.write_text(
        f"#!/bin/sh\nprintf '%s  -\\n' '{expected_sha}'\n", encoding="utf-8"
    )
    fake_sha.chmod(0o755)

    path_parts = [str(fake_bin)]
    if ownership == "embedded-on-path":
        path_parts.append(str(binary.parent))
    path_parts.append(os.defpath)
    env = {
        **{
            key: value
            for key, value in os.environ.items()
            if not key.startswith("WGSEXTRACT_")
        },
        "HOME": str(home),
        "PATH": os.pathsep.join(path_parts),
        "PIXI": "",
        "PIXI_DOWNLOAD_URL": str(pixi_tarball),
        "WGSEXTRACT_INSTALL_DIR": str(installation),
        "WGSEXTRACT_ARCHIVE_URL": str(archive),
        "WGSEXTRACT_NO_OPEN": "1",
    }
    result = subprocess.run(
        [str(SH), str(ROOT / "install.sh")],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert "updating WGS Extract's Pixi" in result.stdout
    assert "0.82.0" in binary.read_text(encoding="utf-8")
    assert (installation / "wgsextract").is_file()


@pytest.mark.parametrize(
    "attack", ["symlink-embedded", "external-env-home", "external-env-bin"]
)
def test_installer_refuses_unrecorded_external_or_symlinked_pixi(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, attack: str
) -> None:
    archive = _source_archive(
        tmp_path_factory,
        tmp_path / "source.tar.gz",
        '[workspace]\nrequires-pixi = ">=0.82.0"\nplatforms = ["linux-64", "linux-aarch64", "osx-arm64", "osx-64"]\n',
        include_uninstall=False,
    )
    home = tmp_path / "home"
    external_home = tmp_path / "external-pixi"
    binary = external_home / "bin/pixi"
    binary.parent.mkdir(parents=True)
    binary.write_text(
        '#!/bin/sh\nif [ "$1" = "--version" ]; then echo "pixi 0.69.0"; else exit 99; fi\n',
        encoding="utf-8",
    )
    binary.chmod(0o755)
    installation = tmp_path / "installation"
    installation.mkdir()
    env = {
        **{
            key: value
            for key, value in os.environ.items()
            if not key.startswith("WGSEXTRACT_")
        },
        "HOME": str(home),
        "PATH": str(binary.parent) + os.pathsep + os.defpath,
        "PIXI": "",
        "WGSEXTRACT_INSTALL_DIR": str(installation),
        "WGSEXTRACT_ARCHIVE_URL": str(archive),
    }
    if attack == "symlink-embedded":
        (installation / ".pixi").symlink_to(external_home, target_is_directory=True)
    elif attack == "external-env-home":
        env["WGSEXTRACT_PIXI_HOME"] = str(external_home)
    else:
        env["WGSEXTRACT_PIXI_BIN_DIR"] = str(binary.parent)

    result = subprocess.run(
        [str(SH), str(ROOT / "install.sh")],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert result.returncode == 1
    assert "self-update" in result.stderr
    assert "0.69.0" in binary.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "requirement",
    [None, 'requires-pixi = "unsupported"', 'requires-pixi = ">=0.82"'],
    ids=["no-minimum", "invalid-constraint", "incomplete-version"],
)
def test_1138_pinned_release_without_pixi_minimum_installs_but_bad_constraint_fails(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    requirement: str | None,
) -> None:
    manifest = '[workspace]\nplatforms = ["linux-64", "linux-aarch64", "osx-arm64", "osx-64"]\n'
    if requirement:
        manifest += requirement + "\n"
    archive = _source_archive(
        tmp_path_factory,
        tmp_path / "source.tar.gz",
        manifest,
    )
    binary = tmp_path / "pixi"
    binary.write_text(
        '#!/bin/sh\nif [ "$1" = "--version" ]; then echo "pixi 0.69.0"; fi\n',
        encoding="utf-8",
    )
    binary.chmod(0o755)
    installation = tmp_path / "installation"
    app = installation / "app"
    app.mkdir(parents=True)
    (app / "keep").write_text("existing app", encoding="utf-8")
    result = subprocess.run(
        [str(SH), str(ROOT / "install.sh")],
        env={
            **{
                key: value
                for key, value in os.environ.items()
                if not key.startswith("WGSEXTRACT_")
            },
            "HOME": str(tmp_path),
            "PIXI": str(binary),
            # #1337: a successful macOS install would open Finder on tmp_path.
            "WGSEXTRACT_NO_OPEN": "1",
            "WGSEXTRACT_INSTALL_DIR": str(installation),
            "WGSEXTRACT_RELEASE_TAG": "v0.6.5",
            "WGSEXTRACT_ARCHIVE_URL": str(archive),
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    if requirement is None:
        assert result.returncode == 0, result.stderr
        assert (app / "pixi.toml").read_text(encoding="utf-8") == manifest
        assert (installation / "wgsextract").is_file()
    else:
        assert result.returncode == 1
        assert "Cannot read the minimum Pixi version" in result.stderr
        assert (app / "keep").read_text(encoding="utf-8") == "existing app"


@pytest.mark.parametrize(
    ("valid_digest", "cleanup_fails"),
    [(False, False), (False, True), (True, False)],
    ids=["bad-digest", "failed-cleanup", "valid-digest"],
)
def test_1717_installer_verifies_source_digest_and_expands_tilde(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    valid_digest: bool,
    cleanup_fails: bool,
) -> None:
    archive = _source_archive(
        tmp_path_factory,
        tmp_path / "source.tar.gz",
        '[workspace]\nplatforms = ["linux-64", "linux-aarch64", "osx-arm64", "osx-64"]\n'
        'requires-pixi = ">=0.82.0,<1" # minimum and upper bound\n',
    )
    digest = (
        hashlib.sha256(archive.read_bytes()).hexdigest() if valid_digest else "0" * 64
    )
    binary = tmp_path / "pixi"
    binary.write_text(
        '#!/bin/sh\nif [ "$1" = "--version" ]; then echo "pixi 0.83.0-beta.1"; fi\n',
        encoding="utf-8",
    )
    binary.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    path = os.environ.get("PATH", os.defpath)
    if cleanup_fails:
        fake_bin = tmp_path / "fake-bin"
        fake_bin.mkdir()
        rm = fake_bin / "rm"
        rm.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        rm.chmod(0o755)
        path = str(fake_bin) + os.pathsep + path
    result = subprocess.run(
        [str(SH), str(ROOT / "install.sh"), "--archive-sha256", digest],
        env={
            **os.environ,
            "HOME": str(home),
            "PATH": path,
            "PIXI": str(binary),
            "WGSEXTRACT_NO_OPEN": "1",
            "WGSEXTRACT_INSTALL_DIR": "~/install",
            "WGSEXTRACT_BIN_DIR": "~/bin",
            "WGSEXTRACT_PIXI_CACHE_DIR": "~/cache",
            "WGSEXTRACT_PIXI_ENV_DIR": "~/envs",
            "WGSEXTRACT_ARCHIVE_URL": str(archive),
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=15,
    )

    if valid_digest:
        assert result.returncode == 0, result.stderr
        assert (home / "install/app/pixi.toml").is_file()
        assert (home / "bin/wgsextract").is_file()
        assert (home / "cache").is_dir()
        assert str(home / "envs") in (home / "install/app/.pixi/config.toml").read_text(
            encoding="utf-8"
        )
    else:
        assert result.returncode != 0
        assert "SHA-256 verification failed" in result.stderr
        assert not (home / "install/app").exists()
        assert not (home / "install/.app-install-lock").exists()


@pytest.mark.parametrize(
    "compiler",
    ["usr/bin/clang", "Toolchains/XcodeDefault.xctoolchain/usr/bin/clang", None],
    ids=["command-line-tools", "full-xcode", "missing-compiler"],
)
def test_issue_801_macos_preflight_does_not_initialize_developer_state(
    tmp_path: Path,
    compiler: str | None,
) -> None:
    developer = tmp_path / "selected developer"
    if compiler:
        clang = developer / compiler
        clang.parent.mkdir(parents=True)
        clang.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        clang.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    select = tmp_path / "xcode-select"
    select.write_text(f"#!/bin/sh\nprintf '%s\\n' '{developer}'\n", encoding="utf-8")
    select.chmod(0o755)
    xcrun = tmp_path / "xcrun"
    xcrun.write_text(
        '#!/bin/sh\nmkdir -p "$HOME/Library/Developer/CoreSimulator"\n',
        encoding="utf-8",
    )
    xcrun.chmod(0o755)
    source = _install_script_text()
    preflight = source.split("verify_xcode_command_line_tools() {", 1)[1].split(
        "\nresolve_latest_release_tag()", 1
    )[0]
    preflight = preflight.replace("/usr/bin/xcode-select", f"'{select}'").replace(
        "/usr/bin/xcrun", f"'{xcrun}'"
    )

    result = subprocess.run(
        [
            str(SH),
            "-c",
            "log() { printf '%s\\n' \"$*\"; }\nOS_NAME=Darwin\n"
            "verify_xcode_command_line_tools() {"
            + preflight
            + "\nverify_xcode_command_line_tools",
        ],
        env={**os.environ, "HOME": str(home)},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
    )

    assert result.returncode == (0 if compiler else 1), result.stderr
    assert not list(home.iterdir())
    if compiler:
        assert str(developer) in result.stdout
    else:
        assert "clang is not available" in result.stderr


@pytest.mark.parametrize("architecture", ["aarch64", "arm64"])
@pytest.mark.parametrize(
    "parent_path", [True, False], ids=["with-path", "without-path"]
)
def test_linux_arm_reaches_normal_dependency_setup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    architecture: str,
    parent_path: bool,
) -> None:
    if not parent_path:
        monkeypatch.delenv("PATH", raising=False)
    commands = tmp_path / "commands"
    commands.mkdir()
    uname = commands / "uname"
    uname.write_text(
        f'#!/bin/sh\ncase "$1" in -s) echo Linux;; -m) echo {architecture};; esac\n',
        encoding="utf-8",
        newline="\n",
    )
    uname.chmod(0o755)
    marker = tmp_path / "unexpected-command"
    for name in ("curl", "tar", "gzip", "pixi"):
        command = commands / name
        command.write_text(
            f"#!/bin/sh\nprintf invoked > '{marker}'\nexit 99\n",
            encoding="utf-8",
            newline="\n",
        )
        command.chmod(0o755)
    installation = tmp_path / "installation"
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "PATH": os.pathsep.join(
            path for path in (str(commands), os.environ.get("PATH", os.defpath)) if path
        ),
        "WGSEXTRACT_INSTALL_DIR": str(installation),
        "WGSEXTRACT_ARCHIVE_URL": "https://example.invalid/source.tar.gz",
        "PIXI": str(tmp_path / "missing-pixi"),
    }
    result = subprocess.run(
        [str(SH), str(ROOT / "install.sh")],
        env=env,
        input="",
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
    )
    assert result.returncode == 1
    assert "PIXI is set but is not executable" in result.stderr
    assert "Native Linux ARM64" not in result.stderr
    assert not marker.exists()
    assert not installation.exists()


@pytest.mark.parametrize("architecture", ["aarch64", "arm64"])
def test_linux_arm_pixi_asset_is_native(tmp_path: Path, architecture: str) -> None:
    commands = tmp_path / "commands"
    commands.mkdir()
    uname = commands / "uname"
    uname.write_text(
        f'#!/bin/sh\ncase "$1" in -s) echo Linux;; -m) echo {architecture};; esac\n',
        encoding="utf-8",
    )
    uname.chmod(0o755)
    source = _install_script_text()
    function = source.split("pixi_asset_name() {", 1)[1].split(
        "\nmake_staging_directory()", 1
    )[0]
    result = subprocess.run(
        [str(SH), "-c", "pixi_asset_name() {" + function + "\npixi_asset_name"],
        env={"PATH": str(commands)},
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    assert result.stdout == "pixi-aarch64-unknown-linux-musl.tar.gz"


@pytest.mark.parametrize("architecture", ["aarch64", "arm64"])
@pytest.mark.parametrize(
    ("declaration", "supported", "existing_app"),
    [
        ('platforms = ["linux-64"]', False, False),
        ('platforms = ["linux-64"]', False, True),
        ('platforms = ["linux-aarch64-other"]', False, True),
        ('platforms = ["linux-64"] # "linux-aarch64"', False, True),
        (
            'platforms = ["linux-64"]\n[feature.optional]\n'
            'platforms = ["linux-aarch64"]',
            False,
            True,
        ),
        ('platforms = ["linux-64", "linux-aarch64", "win-64"]', True, False),
        ('platforms = ["linux-64", "linux-aarch64", "win-64"]', True, True),
        ("platforms = ['linux-aarch64', 'linux-64']", True, True),
        ('platforms = [\n "linux-aarch64",\n]', True, False),
        ('platforms = ["linux-64",\n "linux-aarch64"]', True, True),
        (
            "platforms = [ # a comment with ]\n"
            ' "linux-64", # another ]\n "linux-aarch64",\n]',
            True,
            False,
        ),
        ('platforms = [\n "linux-64",\n]', False, False),
        (
            'platforms = [\n "linux-aarch64-other",\n'
            ' # "linux-aarch64"\n]\n[feature.optional]\n'
            'platforms = ["linux-aarch64"]',
            False,
            True,
        ),
        ('[feature.optional]\nplatforms = ["linux-aarch64"]', False, False),
    ],
)
def test_linux_arm_validates_downloaded_ref_before_pixi_or_app_changes(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    architecture: str,
    declaration: str,
    supported: bool,
    existing_app: bool,
) -> None:
    commands = tmp_path / "commands"
    commands.mkdir()
    uname = commands / "uname"
    uname.write_text(
        f'#!/bin/sh\ncase "$1" in -s) echo Linux;; -m) echo {architecture};; esac\n',
        encoding="utf-8",
    )
    uname.chmod(0o755)
    network_marker = tmp_path / "network-invoked"
    curl = commands / "curl"
    curl.write_text(
        f"#!/bin/sh\nprintf invoked > '{network_marker}'\nexit 99\n", encoding="utf-8"
    )
    curl.chmod(0o755)
    pixi_marker = tmp_path / "pixi-invoked"
    if supported:
        pixi = commands / "pixi"
        pixi.write_text(
            '#!/bin/sh\nif [ "$1" = "--version" ]; then echo "pixi 0.82.0"; exit; fi\n'
            f'printf "%s\\n" "$*" >> \'{pixi_marker}\'\n',
            encoding="utf-8",
        )
        pixi.chmod(0o755)

    manifest_text = '[workspace]\nrequires-pixi = ">=0.82.0"\n' + declaration + "\n"
    archive = _source_archive(
        tmp_path_factory,
        tmp_path / "source.tar.gz",
        manifest_text,
    )

    installation = tmp_path / "installation"
    app = installation / "app"
    launcher = installation / "wgsextract"
    if existing_app:
        app.mkdir(parents=True)
        (app / "existing-app").write_text(
            "preserve until payload is validated", encoding="utf-8"
        )
        launcher.write_text("existing launcher", encoding="utf-8")
    before = {
        path.relative_to(installation): path.read_bytes() if path.is_file() else None
        for path in installation.rglob("*")
    }
    home = tmp_path / "home"
    home.mkdir()
    ref = "main" if supported else "v0.6.5"
    env = {
        **{
            key: value
            for key, value in os.environ.items()
            if not key.startswith("WGSEXTRACT_")
        },
        "HOME": str(home),
        "PATH": os.pathsep.join((str(commands), os.defpath)),
        "WGSEXTRACT_INSTALL_DIR": str(installation),
        "WGSEXTRACT_ARCHIVE_URL": str(archive),
        "WGSEXTRACT_REF": ref,
        "PIXI": "",
    }
    result = subprocess.run(
        [str(SH), str(ROOT / "install.sh")],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
    )
    assert not network_marker.exists()
    assert not list(installation.glob(".source-download*"))
    if supported:
        assert result.returncode == 0, result.stderr
        assert "install --locked" in pixi_marker.read_text(encoding="utf-8")
        assert (app / "pixi.toml").read_text(encoding="utf-8") == manifest_text
        assert launcher.read_text(encoding="utf-8") != "existing launcher"
        assert (installation / "uninstall.sh").exists()
        assert (installation / "install-manifest.json").exists()
    else:
        assert result.returncode == 1
        assert ref in result.stderr
        assert "No dependencies were installed" in result.stderr
        assert "WGSEXTRACT_REF=main" in result.stderr
        assert not pixi_marker.exists()
        assert not (home / ".pixi").exists()
        if not existing_app:
            assert not installation.exists()
        assert {
            path.relative_to(installation): path.read_bytes()
            if path.is_file()
            else None
            for path in installation.rglob("*")
        } == before


def test_1246_upgrade_keeps_cache_creation_record_across_path_spellings(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    archive = _source_archive(
        tmp_path_factory,
        tmp_path / "source.tar.gz",
        '[workspace]\nplatforms = ["linux-64", "linux-aarch64", "osx-arm64", "osx-64"]\n',
    )
    binary = tmp_path / "pixi"
    binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    binary.chmod(0o755)
    installation = tmp_path / "installation"
    cache = tmp_path / "pixi-cache"
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("WGSEXTRACT_")},
        "HOME": str(tmp_path),
        "PIXI": str(binary),
        "WGSEXTRACT_INSTALL_DIR": str(installation),
        "WGSEXTRACT_ARCHIVE_URL": str(archive),
        "WGSEXTRACT_NO_OPEN": "1",
    }
    # The first install creates the cache; the upgrade names it without the slash.
    for spelling in (f"{cache}/", str(cache)):
        result = subprocess.run(
            [str(SH), str(ROOT / "install.sh")],
            env={**env, "WGSEXTRACT_PIXI_CACHE_DIR": spelling},
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
        )
        assert result.returncode == 0, result.stderr

    result = subprocess.run(
        [str(SH), str(installation / "uninstall.sh"), "--yes", "--keep-pixi"],
        env={k: v for k, v in env.items() if k != "PIXI"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )

    assert result.returncode == 0, result.stderr
    assert not cache.exists()
    assert not installation.exists()


@pytest.mark.parametrize(
    ("release_kind", "task_cmd"),
    [
        ("pre_rename", f"wgsextract {'de' + 'ps'} check"),
        ("current", "wgsextract tools check"),
    ],
)
@pytest.mark.parametrize("relative_pixi", ["absolute", "dot", "cdpath"])
def test_2181_installer_runs_manifest_deps_check_task(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    release_kind: str,
    task_cmd: str,
    relative_pixi: str,
) -> None:
    """install.sh runs the downloaded release's own deps-check task so both
    pre-#2181 and current releases verify cleanly."""
    manifest = (
        '[workspace]\nplatforms = ["linux-64", "linux-aarch64", "osx-arm64", "osx-64"]\n'
        f'\n[tasks]\ndeps-check = "{task_cmd}"\n'
    )
    archive = _source_archive(
        tmp_path_factory,
        tmp_path / f"source-{release_kind}.tar.gz",
        manifest,
    )
    installation = tmp_path / f"install-{release_kind}"
    seen_log = tmp_path / f"seen-{release_kind}.log"
    binary = tmp_path / f"pixi-{release_kind}"
    if relative_pixi == "cdpath":
        binary = tmp_path / "tools" / binary.name
        binary.parent.mkdir()
        (tmp_path / "elsewhere" / "tools").mkdir(parents=True)
    binary.write_text(
        "#!/bin/sh\nset -eu\n"
        'if [ "$1" = run ] && [ "${2:-}" = --environment ] && [ "${3:-}" = default ] && [ "${4:-}" = --manifest-path ] && [ "${6:-}" = deps-check ]; then\n'
        '  test -f "$5"\n'
        f'  grep -F \'deps-check = "{task_cmd}"\' "$5" >> "{seen_log}"\n'
        "fi\n",
        encoding="utf-8",
    )
    binary.chmod(0o755)
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("WGSEXTRACT_")},
        "HOME": str(tmp_path),
        "PIXI": {
            "absolute": str(binary),
            "dot": "./" + binary.name,
            "cdpath": "tools/" + binary.name,
        }[relative_pixi],
        "CDPATH": str(tmp_path / "elsewhere"),
        "WGSEXTRACT_INSTALL_DIR": str(installation),
        "WGSEXTRACT_ARCHIVE_URL": str(archive),
        "WGSEXTRACT_NO_OPEN": "1",
    }
    result = subprocess.run(
        [str(SH), str(ROOT / "install.sh")],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert f'deps-check = "{task_cmd}"' in seen_log.read_text(encoding="utf-8")


@pytest.mark.parametrize("list_result", ["releases", "failure", "empty"])
def test_2850_data_latest_falls_back_to_cli_release(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    list_result: str,
) -> None:
    import json

    from tests.installer_release_helpers import releases_list

    archive = _source_archive(
        tmp_path_factory,
        tmp_path / "source.tar.gz",
        '[workspace]\nplatforms = ["linux-64", "linux-aarch64", "osx-arm64", "osx-64"]\n',
    )
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    payload = tmp_path / "releases.json"
    payload.write_text(
        json.dumps(releases_list() if list_result == "releases" else []),
        encoding="utf-8",
    )
    commands = tmp_path / "commands"
    commands.mkdir()
    curl = commands / "curl"
    curl.write_text(
        '#!/bin/sh\nset -eu\noutput=""\n'
        'while [ "$#" -gt 0 ]; do\n'
        '  case "$1" in -o) shift; output="$1";; esac\n'
        '  url="$1"; shift\ndone\n'
        'case "$url" in\n'
        '  */releases/latest) printf "%s" '
        '"https://github.com/WGSExtract/wgsextract-cli/releases/tag/reference-bootstrap-v1.0.3";;\n'
        '  "https://api.github.com/repos/WGSExtract/wgsextract-cli/releases?per_page=100")\n'
        + (
            "    exit 22;;\n"
            if list_result == "failure"
            else f'    cat "{payload}";;\n'
        )
        + "  */releases/download/v0.18.0/wgsextract-cli-source.tar.gz.sha256)\n"
        f'    printf "%s\\n" "{digest}" > "$output";;\n'
        "  */releases/download/v0.18.0/wgsextract-cli-source.tar.gz)\n"
        f'    cp "{archive}" "$output";;\n'
        '  *) echo "unexpected curl URL: $url" >&2; exit 99;;\nesac\n',
        encoding="utf-8",
    )
    curl.chmod(0o755)
    pixi = commands / "pixi"
    pixi.write_text('#!/bin/sh\necho "pixi 0.84.1"\n', encoding="utf-8")
    pixi.chmod(0o755)
    installation = tmp_path / "installation"
    result = subprocess.run(
        [str(SH), str(ROOT / "install.sh")],
        env={
            **{k: v for k, v in os.environ.items() if not k.startswith("WGSEXTRACT_")},
            "HOME": str(tmp_path),
            "PATH": str(commands) + os.pathsep + os.environ.get("PATH", os.defpath),
            "PIXI": str(pixi),
            "WGSEXTRACT_NO_OPEN": "1",
            "WGSEXTRACT_INSTALL_DIR": str(installation),
        },
        capture_output=True,
        text=True,
        timeout=20,
    )
    if list_result == "releases":
        assert result.returncode == 0, result.stderr
        record = json.loads((installation / "install-manifest.json").read_text())
        assert record["wgsextractRef"] == "v0.18.0"
        assert (installation / "wgsextract").is_file()
    else:
        assert result.returncode != 0
        assert "Could not determine latest release tag" in result.stderr
        assert "WGSEXTRACT_RELEASE_TAG=<tag>" in result.stderr
        assert not (installation / "app").exists()


def test_3007_setup_in_activated_shell_uses_own_default(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    import json

    archive = _source_archive(
        tmp_path_factory,
        tmp_path / "source.tar.gz",
        '[workspace]\nplatforms = ["linux-64", "linux-aarch64", "osx-arm64", "osx-64"]\n',
    )
    home = tmp_path / "home café"
    home.mkdir()
    app = home / "installed tools/app"
    pixi = tmp_path / "pixi"
    pixi.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = run ]; then\n'
        '  case " $* " in *" --environment default "*) ;; *) exit 31;; esac\n'
        '  case " $* " in *" --manifest-path "*) ;; *) exit 32;; esac\n'
        "fi\n",
        encoding="utf-8",
    )
    pixi.chmod(0o755)
    variables = json.loads((ROOT / "tests/fixtures/pixi-dev-shell.json").read_text())
    activated = {k: v.format(app=app, pixi=pixi) for k, v in variables.items()}
    activated["PATH"] = (
        str(app / ".pixi/envs/dev/bin") + os.pathsep + os.environ["PATH"]
    )
    result = subprocess.run(
        [str(SH), str(ROOT / "install.sh")],
        env={
            **os.environ,
            **activated,
            "HOME": str(home),
            "PIXI": str(pixi),
            "WGSEXTRACT_NO_OPEN": "1",
            "WGSEXTRACT_INSTALL_DIR": str(app.parent),
            "WGSEXTRACT_BIN_DIR": str(home / "bin"),
            "WGSEXTRACT_ARCHIVE_URL": str(archive),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    launcher = (home / "bin/wgsextract").read_text()
    assert "--environment default" in launcher


def test_m28_download_has_stall_deadline(tmp_path):
    script = _install_script_text()
    functions = script[
        script.index("expand_home_path() {") : script.index("github_codeload_url() {")
    ]
    result = subprocess.run(
        [
            str(SH),
            "-c",
            functions
            + '\ncurl() { printf "%s\\n" "$@"; }\ndownload_with_retry https://example.org/source archive\n',
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    args = result.stdout.splitlines()
    for option in ("--connect-timeout", "--speed-time", "--speed-limit"):
        assert option in args
        assert int(args[args.index(option) + 1]) > 0

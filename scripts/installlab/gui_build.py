"""Build the WGS Extract app the lab tests, from its source (gui/): the
macOS DMG (and the bundle-test runner), the Windows installer (cross-built), and
the Linux .deb (built in a container). Every run builds them anew, so a stale
build is never what passes.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

from scripts.installlab import apt_cache, windows_vm
from scripts.installlab.housekeeping import mark_used


def log(message: str) -> None:
    windows_vm.log(message)


def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
    result: subprocess.CompletedProcess[str] = subprocess.run(  # type: ignore[call-overload]
        cmd, text=True, encoding="utf-8", check=True, **kwargs
    )
    return result


def build_gui_artifacts(
    gui_repo: Path, dmg: Path | None, serve: Path
) -> tuple[bool, str]:
    """Stage the DMG and any external runner; return its signature and runtime.

    Current Tauri apps include their Node runner. The last SwiftUI release
    needs a runner built from its matching source checkout.
    """
    apple = gui_repo / "platform" / "apple"
    if dmg is None:
        legacy = apple.is_dir()
        command = (
            ["make", "package", "PLATFORM=swiftui-macos"]
            if legacy
            else [sys.executable, "tools/tasks.py", "package", "tauri"]
        )
        log("Packaging the macOS app...")
        run(command, cwd=gui_repo)
        dmg = max(
            (gui_repo / "out" / "release" / ("swiftui" if legacy else "tauri")).glob(
                "WGSExtract*.dmg"
            ),
            key=lambda p: p.stat().st_mtime,
        )
    shutil.copy2(dmg, serve / "WGSExtract.dmg")
    mount = Path(tempfile.mkdtemp(prefix="wgse-lab-dmg-"))
    attached = False
    try:
        run(
            [
                "hdiutil",
                "attach",
                "-nobrowse",
                "-readonly",
                "-mountpoint",
                str(mount),
                str(dmg),
            ]
        )
        attached = True
        macos_dir = mount / "WGSExtract.app" / "Contents" / "MacOS"
        resources = mount / "WGSExtract.app" / "Contents" / "Resources"
        has_daemon = (macos_dir / "wgsextractd").is_file() or (
            resources / "daemon" / "wgsextractd"
        ).is_file()
        has_legacy_node = (resources / "node" / "bin" / "node").is_file()
        tauri = has_daemon or has_legacy_node
        if has_daemon:
            pass  # wgsextractd ships its own `test-bundle` subcommand.
        elif has_legacy_node:
            runner = resources / "app/dist/web/src/server/bundle-test-cli.js"
            if not runner.is_file():
                raise FileNotFoundError(
                    f"App is missing its bundle-test runner: {runner}"
                )
        else:
            log("Building the matching SwiftUI bundle-test runner...")
            run(
                ["swift", "build", "-c", "release", "--product", "gui-for-cli"],
                cwd=apple,
            )
            release = apple / ".build" / "release"
            with tarfile.open(serve / "gui-runner.tar.gz", "w:gz") as tar:
                for name in ("gui-for-cli", "gui-for-cli_GUIForCLICore.bundle"):
                    tar.add(release / name, arcname=name)
        info = subprocess.run(
            ["codesign", "-dv", "--verbose=2", str(mount / "WGSExtract.app")],
            capture_output=True,
            text=True,
            encoding="utf-8",
        ).stderr
    finally:
        if attached:
            run(["hdiutil", "detach", str(mount)])
        mount.rmdir()
    return "Authority=Developer ID Application" in info, "tauri" if tauri else "swiftui"


def build_windows_gui_installer(
    gui_repo: Path | None, installer: Path | None, serve: Path, *, use_apt_cache: bool
) -> tuple[str, bool]:
    """The app's NSIS installer, cross-built from gui_repo unless one is given;
    returns its name and whether it carries an Authenticode signature (the
    guest checks that it verifies)."""
    if installer is None:
        assert gui_repo is not None
        if sys.platform == "darwin":
            log(
                "Building the Windows installer (make package PLATFORM=tauri-windows-cross)..."
            )
            run(["make", "package", "PLATFORM=tauri-windows-cross"], cwd=gui_repo)
            (installer,) = (gui_repo / "out" / "release" / "tauri-windows").glob(
                "*-setup.exe"
            )
        else:
            log("Cross-building the Windows installer in an Ubuntu container...")
            out = serve.parent / "windows-build"
            out.mkdir()
            in_container(
                gui_repo,
                out,
                WINDOWS_GUI_BUILD,
                "windows-gui-build",
                apt_cache.WINDOWS_GUI_BUILD_PACKAGES,
                use_apt_cache=use_apt_cache,
            )
            (installer,) = out.glob("*-setup.exe")
    shutil.copy2(installer, serve / installer.name)
    return installer.name, pe_has_signature(installer)


# The same cross-build on Linux hosts, whose distributions may not package NSIS
# or cargo-xwin: in an Ubuntu container, with the Linux build's Cargo volumes.
WINDOWS_GUI_BUILD = """
set -eu
# clang-cl, llvm-rc and lld-link live in LLVM's own bin directory.
export PATH="$(ls -d /usr/lib/llvm-*/bin | sort -V | tail -1):$PATH"
/root/.cargo/bin/cargo --version 2>/dev/null || curl -fsSL https://sh.rustup.rs | sh -s -- -y --profile minimal
. /root/.cargo/env
rustup target add x86_64-pc-windows-msvc
cargo xwin --version 2>/dev/null || cargo install --locked cargo-xwin
curl -fsSL https://nodejs.org/dist/v24.22.0/node-v24.22.0-linux-x64.tar.xz | tar -xJ -C /opt
export PATH=/opt/node-v24.22.0-linux-x64/bin:$PATH
mkdir -p /build/src && tar -xzf /out/src.tar.gz -C /build/src
if [ -f /build/src/daemon/go.mod ]; then
  GO_VER="$(awk '/^go / {print $2; exit}' /build/src/daemon/go.mod)"
  curl -fsSL "https://go.dev/dl/go${GO_VER}.linux-amd64.tar.gz" | tar -xz -C /opt
  export PATH=/opt/go/bin:$PATH
  cd /build/src/gui
else
  cd /build/src
fi
if [ -f app/package.json ]; then
  npm ci --prefix app --no-audit --no-fund >/dev/null
else
  npm ci --prefix platform/typescript --no-audit --no-fund >/dev/null
fi
make package PLATFORM=tauri-windows-cross PYTHON=python3
cp out/release/tauri-windows/*-setup.exe /out/
chown -R "$HOST_UID:$HOST_GID" /out
"""


# Builds the Linux packages the way `make package PLATFORM=tauri` does on Linux,
# in an amd64 Ubuntu container (Tauri can't cross-build them). Cargo's registry
# and the build tree persist in Docker volumes between builds.
LINUX_GUI_BUILD = """
set -eu
/root/.cargo/bin/cargo --version 2>/dev/null || curl -fsSL https://sh.rustup.rs | sh -s -- -y --profile minimal
. /root/.cargo/env
curl -fsSL https://nodejs.org/dist/v24.22.0/node-v24.22.0-linux-x64.tar.xz | tar -xJ -C /opt
export PATH=/opt/node-v24.22.0-linux-x64/bin:$PATH
mkdir -p /build/src && tar -xzf /out/src.tar.gz -C /build/src
if [ -f /build/src/daemon/go.mod ]; then
  GO_VER="$(awk '/^go / {print $2; exit}' /build/src/daemon/go.mod)"
  curl -fsSL "https://go.dev/dl/go${GO_VER}.linux-amd64.tar.gz" | tar -xz -C /opt
  export PATH=/opt/go/bin:$PATH
  cd /build/src/gui/app
else
  cd /build/src/platform/typescript
fi
npm ci --no-audit --no-fund >/dev/null
# The target volume persists between builds (for speed); an earlier version's
# .deb would still be in the bundle dir.
rm -rf /build/target/release/bundle/deb
CARGO_TARGET_DIR=/build/target TAURI_DIST_BUNDLES=deb npm run tauri:dist
cp /build/target/release/bundle/deb/*.deb /out/
chown -R "$HOST_UID:$HOST_GID" /out
"""


def build_linux_gui_package(
    gui_repo: Path | None, package: Path | None, serve: Path, *, use_apt_cache: bool
) -> str:
    """The app's .deb, built from gui_repo unless one is given; returns its name."""
    if package is None:
        assert gui_repo is not None
        log("Building the Linux .deb in an amd64 Ubuntu container (takes a while)...")
        out = serve.parent / "linux-build"
        out.mkdir()
        in_container(
            gui_repo,
            out,
            LINUX_GUI_BUILD,
            "linux-gui-build",
            apt_cache.LINUX_GUI_BUILD_PACKAGES,
            use_apt_cache=use_apt_cache,
        )
        (package,) = out.glob("*.deb")
    shutil.copy2(package, serve / package.name)
    return package.name


def in_container(
    gui_repo: Path,
    out: Path,
    script: str,
    profile: str,
    packages: tuple[str, ...],
    *,
    use_apt_cache: bool,
) -> None:
    """Run a build script in an amd64 Ubuntu container on a tarball of the
    checkout's files (at /out/src.tar.gz); it leaves its products in out."""
    if sys.platform == "win32":
        raise OSError("Building the Linux GUI in a container requires a Unix host")
    repo_parent = gui_repo.parent
    has_monorepo_daemon = (repo_parent / "daemon" / "go.mod").is_file()
    if has_monorepo_daemon:
        subtrees = [gui_repo.name, "daemon", "LICENSE", "NOTICE"]
        if (repo_parent / "src" / "wgsextract_cli" / "policy").is_dir():
            subtrees.append("src/wgsextract_cli/policy")
        listed = run(
            ["git", "ls-files", "-co", "--exclude-standard", "-z", "--", *subtrees],
            cwd=repo_parent, capture_output=True,
        ).stdout.split("\0")  # fmt: skip
        archive_root = repo_parent
    else:
        listed = run(
            ["git", "ls-files", "-co", "--exclude-standard", "-z"],
            cwd=gui_repo, capture_output=True,
        ).stdout.split("\0")  # fmt: skip
        archive_root = gui_repo
    with tarfile.open(out / "src.tar.gz", "w:gz") as tar:
        for rel in filter(None, listed):
            if (archive_root / rel).exists() or (archive_root / rel).is_symlink():
                tar.add(archive_root / rel, arcname=rel, recursive=False)
    for used in ("docker:gui-build", f"docker:{apt_cache.UBUNTU_IMAGE}"):
        mark_used(used)
    apt_cache.run_with_apt(
        windows_vm.docker(), "amd64",
        ["-e", f"HOST_UID={os.getuid()}", "-e", f"HOST_GID={os.getgid()}",
         "-v", f"{out}:/out", "-v", "wgse-lab-gui-cargo:/root/.cargo",
         "-v", "wgse-lab-gui-rustup:/root/.rustup", "-v", "wgse-lab-gui-target:/build/target"],
        ["bash", "-ec", script],
        profile, packages, use_cache=use_apt_cache,
    )  # fmt: skip


def pe_has_signature(path: Path) -> bool:
    """Whether a PE file has an Authenticode certificate table."""
    data = path.read_bytes()
    pe = int.from_bytes(data[0x3C:0x40], "little")
    optional = pe + 24
    magic = int.from_bytes(data[optional : optional + 2], "little")
    # The security entry is data directory 4 (directories: PE32 at 96, PE32+ at 112).
    entry = optional + (112 if magic == 0x20B else 96) + 4 * 8
    return int.from_bytes(data[entry + 4 : entry + 8], "little") > 0

#!/usr/bin/env python3
"""Shared project setup and smoke checks, after user tool bootstrapping."""

from __future__ import annotations

import argparse
import errno
import http.client
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = ROOT.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.safe_kill import safe_killpg  # noqa: E402

LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
# Windows NTSTATUS STATUS_STACK_BUFFER_OVERRUN (0xC0000409), surfaced as
# unsigned 3221226505 or signed -1073740791 by Windows/Python.
WINDOWS_STACK_BUFFER_OVERRUN_CODES = frozenset({3221226505, -1073740791})
NPM_DEBUG_LOG_TAIL_LINES = 80


def run(*args: str) -> None:
    print("+", " ".join(args), flush=True)
    subprocess.run([shutil.which(args[0]) or args[0], *args[1:]], check=True)


def is_windows_stack_buffer_overrun(returncode: int) -> bool:
    return sys.platform == "win32" and returncode in WINDOWS_STACK_BUFFER_OVERRUN_CODES


def capture_command_output(*args: str) -> str:
    executable = shutil.which(args[0]) or args[0]
    try:
        result = subprocess.run(
            [executable, *args[1:]],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return f"unavailable ({error})"
    output = result.stdout.strip()
    if result.returncode == 0 and output:
        return output
    detail = result.stderr.strip() or output or f"exit {result.returncode}"
    return f"unavailable ({detail})"


def npm_log_directories() -> list[Path]:
    candidates: list[Path] = []
    cache = capture_command_output("npm", "config", "get", "cache")
    if not cache.startswith("unavailable (") and cache.lower() != "undefined":
        candidates.append(Path(cache).expanduser() / "_logs")
    if sys.platform == "win32":
        local_appdata = os.environ.get(
            "LOCALAPPDATA", str(Path.home() / "AppData/Local")
        )
        candidates.append(Path(local_appdata) / "npm-cache" / "_logs")
    else:
        candidates.append(Path.home() / ".npm" / "_logs")
    unique: list[Path] = []
    seen: set[Path] = set()
    for directory in candidates:
        key = Path(os.path.normcase(directory))
        if key not in seen:
            seen.add(key)
            unique.append(directory)
    return unique


def snapshot_npm_debug_logs(log_dirs: list[Path]) -> dict[Path, int]:
    """Record existing npm debug log mtimes so pre-install logs are ignored."""
    snapshot: dict[Path, int] = {}
    for directory in log_dirs:
        if not directory.is_dir():
            continue
        for candidate in directory.glob("*-debug-*.log"):
            try:
                snapshot[candidate] = candidate.stat().st_mtime_ns
            except OSError:
                continue
    return snapshot


def recent_npm_debug_log(
    log_dirs: list[Path],
    since: float,
    *,
    ignore_logs: dict[Path, int] | None = None,
) -> Path | None:
    newest: tuple[int, str, Path] | None = None
    cutoff_ns = int((since - 2.0) * 1_000_000_000)
    for directory in log_dirs:
        if not directory.is_dir():
            continue
        for candidate in directory.glob("*-debug-*.log"):
            try:
                mtime_ns = candidate.stat().st_mtime_ns
            except OSError:
                continue
            if mtime_ns < cutoff_ns:
                continue
            if ignore_logs is not None and ignore_logs.get(candidate) == mtime_ns:
                continue
            key = (mtime_ns, candidate.name, candidate)
            if newest is None or key[:2] > newest[:2]:
                newest = key
    return newest[2] if newest is not None else None


def log_npm_ci_diagnostics(
    command: tuple[str, ...],
    returncode: int,
    *,
    attempt: int,
    since: float,
    retrying: bool,
    log_dirs: list[Path] | None = None,
    archive_dir: Path | None = None,
    ignore_logs: dict[Path, int] | None = None,
) -> None:
    # Pre-retry output goes to stdout so Windows PowerShell 5.1 with
    # $ErrorActionPreference = "Stop" never aborts a retrying setup on stderr.
    stream = sys.stdout if retrying else sys.stderr
    hex_code = f"0x{returncode & 0xFFFFFFFF:08X}"
    # Select and snapshot the failed npm ci attempt's debug log before invoking
    # any further npm command (such as `npm --version`), which would write a
    # newer debug log and shadow the failed install's log.
    directories = npm_log_directories() if log_dirs is None else log_dirs
    debug_log = recent_npm_debug_log(directories, since, ignore_logs=ignore_logs)
    archived_path: Path | None = None
    archive_error: OSError | None = None
    log_lines: list[str] | None = None
    read_error: OSError | None = None
    if debug_log is not None:
        if archive_dir is not None:
            try:
                archive_dir.mkdir(parents=True, exist_ok=True)
                archived = archive_dir / f"npm-ci-attempt{attempt}-{debug_log.name}"
                shutil.copy2(debug_log, archived)
                archived_path = archived
            except OSError as error:
                archive_error = error
        try:
            log_lines = debug_log.read_text(
                encoding="utf-8", errors="replace"
            ).splitlines()
        except OSError as error:
            read_error = error
    node_version = capture_command_output("node", "--version")
    npm_version = capture_command_output("npm", "--version")
    action = (
        "retrying once (CI Windows 0xC0000409 mitigation)"
        if retrying
        else "failing setup"
    )
    print(
        f"npm ci failed on attempt {attempt} ({' '.join(command)}): "
        f"exit {returncode} ({hex_code}); {action}.",
        file=stream,
        flush=True,
    )
    print(
        f"Diagnostics: node {node_version}, npm {npm_version}",
        file=stream,
        flush=True,
    )
    if debug_log is None:
        searched = ", ".join(str(directory) for directory in directories) or "(none)"
        print(
            f"Diagnostics: no recent npm debug log found in {searched}",
            file=stream,
            flush=True,
        )
        return
    if archived_path is not None:
        print(
            f"Diagnostics: archived npm debug log to {archived_path}",
            file=stream,
            flush=True,
        )
    elif archive_error is not None:
        print(
            f"Diagnostics: could not archive npm debug log {debug_log}: {archive_error}",
            file=stream,
            flush=True,
        )
    if read_error is not None:
        print(
            f"Diagnostics: could not read npm debug log {debug_log}: {read_error}",
            file=stream,
            flush=True,
        )
        return
    assert log_lines is not None
    print(f"Diagnostics: npm debug log {debug_log}", file=stream, flush=True)
    if len(log_lines) > NPM_DEBUG_LOG_TAIL_LINES:
        omitted = len(log_lines) - NPM_DEBUG_LOG_TAIL_LINES
        print(
            f"... ({omitted} earlier lines omitted) ...",
            file=stream,
            flush=True,
        )
        log_lines = log_lines[-NPM_DEBUG_LOG_TAIL_LINES:]
    for line in log_lines:
        print(f"  {line}", file=stream, flush=True)


def run_npm_ci(
    prefix: str,
    *extra_args: str,
    retry_on_windows_crash: bool = False,
    log_dirs: list[Path] | None = None,
    archive_dir: Path | None = None,
) -> None:
    command = ("npm", "--prefix", prefix, "ci", *extra_args)
    max_attempts = 2 if retry_on_windows_crash else 1
    # Resolve npm's log directory before running `npm ci` so the cache query
    # itself cannot create a newer debug log after a failed install attempt.
    resolved_log_dirs = npm_log_directories() if log_dirs is None else log_dirs
    for attempt in range(1, max_attempts + 1):
        prior_logs = (
            snapshot_npm_debug_logs(resolved_log_dirs) if log_dirs is None else None
        )
        started_at = time.time()
        try:
            run(*command)
            return
        except subprocess.CalledProcessError as error:
            will_retry = attempt < max_attempts and is_windows_stack_buffer_overrun(
                error.returncode
            )
            log_npm_ci_diagnostics(
                command,
                error.returncode,
                attempt=attempt,
                since=started_at,
                retrying=will_retry,
                log_dirs=resolved_log_dirs,
                archive_dir=(
                    ROOT / "tmp/dev-setup" if archive_dir is None else archive_dir
                ),
                ignore_logs=prior_logs,
            )
            if not will_retry:
                raise


def succeeds(*args: str) -> bool:
    executable = shutil.which(args[0])
    return bool(
        executable
        and subprocess.run(
            [executable, *args[1:]], capture_output=True, check=False
        ).returncode
        == 0
    )


def cargo_home() -> Path:
    configured = os.environ.get("CARGO_HOME")
    return Path(configured).expanduser() if configured else Path.home() / ".cargo"


def cargo_config(home: Path) -> Path:
    """The user's Cargo config file Cargo reads: `config` wins over `config.toml`."""
    legacy = home / "config"
    return legacy if legacy.is_file() else home / "config.toml"


def read_toml(path: Path) -> dict[str, object]:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def rustc_wrapper(home: Path) -> str:
    """The wrapper Cargo runs rustc through (such as sccache), or ""."""
    for name in ("RUSTC_WRAPPER", "CARGO_BUILD_RUSTC_WRAPPER"):
        if os.environ.get(name):
            return os.environ[name]
    build = read_toml(cargo_config(home)).get("build")
    wrapper = build.get("rustc-wrapper") if isinstance(build, dict) else None
    return wrapper if isinstance(wrapper, str) else ""


def sccache_config() -> Path:
    """sccache's config file (its SCCACHE_CONF, or the platform default)."""
    if os.environ.get("SCCACHE_CONF"):
        return Path(os.environ["SCCACHE_CONF"]).expanduser()
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(appdata) / "Mozilla" / "sccache" / "config" / "config"
    if sys.platform == "darwin":
        return (
            Path.home()
            / "Library"
            / "Application Support"
            / "Mozilla.sccache"
            / "config"
        )
    xdg = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(xdg) / "sccache" / "config"


def sccache_basedirs(config: Path) -> list[Path]:
    """The roots sccache strips from paths in its cache keys.

    SCCACHE_BASEDIRS, when set, replaces the config file's list. Raises
    ValueError if the config file exists but isn't valid TOML.
    """
    if os.environ.get("SCCACHE_BASEDIRS"):
        dirs = os.environ["SCCACHE_BASEDIRS"].split(os.pathsep)
    else:
        try:
            text = config.read_text(encoding="utf-8")
        except OSError:
            text = ""
        try:
            configured = tomllib.loads(text).get("basedirs")
        except tomllib.TOMLDecodeError as error:
            raise ValueError(f"{config} is not valid TOML ({error})") from error
        dirs = configured if isinstance(configured, list) else []
    return [Path(d) for d in dirs if isinstance(d, str) and d]


def comparable(path: Path) -> Path:
    return Path(os.path.normcase(path.expanduser().resolve()))


def covers(basedirs: list[Path], root: Path) -> bool:
    """Whether a basedirs entry is root or a parent of it (sccache strips prefixes)."""
    return any(comparable(root).is_relative_to(comparable(d)) for d in basedirs)


def toml_string(value: str) -> str:
    """A TOML string for value; literal quotes keep Windows backslashes as typed."""
    return f"'{value}'" if "'" not in value and "\n" not in value else json.dumps(value)


def compile_cache_advice(home: Path, root: Path, config: Path) -> str | None:
    """Advice for sharing compiled Rust crates across worktrees at root, or None.

    sccache keys Rust compilations on absolute paths, so a cache hit in another
    worktree also needs the worktree's root, or a parent of it, in sccache's
    basedirs.
    """
    wrapper = rustc_wrapper(home)
    if wrapper and "sccache" not in Path(wrapper).name:
        return None
    try:
        basedirs = sccache_basedirs(config)
    except ValueError as error:
        return (
            f"Advisory: sccache's config {error}; fix it, or sccache may fail every "
            "Cargo build. Quote Windows paths with single quotes, e.g. "
            "basedirs = ['C:\\Users\\me\\src'], or double each backslash."
        )
    basedir = (
        f"add this worktree's root (or a folder above it) to sccache's {config}: "
        f"basedirs = [{toml_string(str(root))}]"
    )
    if wrapper:
        if covers(basedirs, root):
            return None
        return f"Advisory: {basedir}, so this worktree reuses other worktrees' compiled Tauri crates."
    enable = (
        f"add 'rustc-wrapper = \"sccache\"' under [build] in {cargo_config(home)}, "
        f"and {basedir}"
    )
    if shutil.which("sccache"):
        return (
            f"Advisory: {enable}, so every worktree reuses compiled Tauri crates "
            "instead of rebuilding them."
        )
    return (
        "Advisory: each worktree rebuilds the Tauri shell from scratch. To share "
        "compiled crates, install sccache ('cargo install sccache --locked'), "
        f"{enable}."
    )


def windows_sdk_installed(root: Path, arch: str) -> bool:
    return any(
        (library.parents[2] / "ucrt" / arch / "ucrt.lib").is_file()
        for library in root.glob(f"*/um/{arch}/kernel32.lib")
    )


def desktop_prerequisites() -> list[str]:
    if sys.platform == "linux":
        if not succeeds(
            "pkg-config", "--exists", "webkit2gtk-4.1", "gtk+-3.0", "librsvg-2.0"
        ) or not shutil.which("cc"):
            return [
                "Debian/Ubuntu: sudo apt-get update && sudo apt-get install "
                "build-essential pkg-config libwebkit2gtk-4.1-dev "
                "libayatana-appindicator3-dev librsvg2-dev patchelf",
                "Fedora: sudo dnf install gcc gcc-c++ make pkgconf-pkg-config "
                "webkit2gtk4.1-devel gtk3-devel libappindicator-gtk3-devel "
                "librsvg2-devel patchelf",
            ]
    elif sys.platform == "darwin":
        if not succeeds("xcode-select", "-p") or not succeeds(
            "xcrun", "--find", "clang"
        ):
            return ["macOS: xcode-select --install (accept the installer dialog)."]
    elif sys.platform == "win32":
        vswhere = (
            Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)"))
            / "Microsoft Visual Studio/Installer/vswhere.exe"
        )
        if (
            not vswhere.exists()
            or not subprocess.run(
                [
                    str(vswhere),
                    "-latest",
                    "-products",
                    "*",
                    "-requires",
                    "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
                    "-property",
                    "installationPath",
                ],
                capture_output=True,
                text=True,
                check=False,
            ).stdout.strip()
        ):
            return [
                "Windows: install Visual Studio Build Tools, selecting "
                "'Desktop development with C++' and a Windows 10/11 SDK: "
                "https://visualstudio.microsoft.com/visual-cpp-build-tools/"
            ]
        kits = (
            Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)"))
            / "Windows Kits/10/Lib"
        )
        arch = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x64"
        if not windows_sdk_installed(kits, arch):
            return [
                "Windows: use Visual Studio Installer > Modify > Individual components "
                "to install a Windows 10/11 SDK (both UM and UCRT libraries are required)."
            ]
        # WebView2 is a runtime, not an SDK; Windows 11 normally includes it.
        roots = (
            Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)")),
            Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData/Local"))),
        )
        if not any(
            (root / "Microsoft/EdgeWebView/Application").is_dir() for root in roots
        ):
            return [
                "Windows: install the WebView2 Evergreen Runtime: "
                "https://developer.microsoft.com/microsoft-edge/webview2/"
            ]
    return []


def smoke(
    command: list[str] | None = None, *, prebuilt_daemon: Path | None = None
) -> None:
    """Exercise the actual server over HTTP, using an ephemeral loopback port."""
    if command is None:
        run("npm", "--prefix", "app", "run", "build")
    log_path = ROOT / "tmp/dev-setup" / ("dev-smoke.log" if command else "smoke.log")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    smoke_url: str | None = None
    with (
        tempfile.TemporaryDirectory(prefix="smoke-", dir=log_path.parent) as directory,
        log_path.open("w", encoding="utf-8") as log,
    ):
        private_root = Path(directory)
        data_root = private_root / "data"
        data_root.mkdir()
        child_env = {
            **os.environ,
            "WGSEXTRACT_GUI_APP_DATA_NAME": f"wgsextract-gui-dev-{private_root.name}",
        }
        if prebuilt_daemon is not None:
            child_env["WGSEXTRACTD_BIN"] = str(prebuilt_daemon.resolve())
        if sys.platform == "win32":
            child_env["LOCALAPPDATA"] = str(data_root)
        elif sys.platform == "darwin":
            child_env["HOME"] = str(data_root)
        else:
            child_env["XDG_DATA_HOME"] = str(data_root)
        process = subprocess.Popen(
            command
            or [
                shutil.which("node") or "node",
                "app/scripts/run-daemon.mjs",
                "--bundle",
                "examples/GitHelper",
                "--port",
                "0",
            ],
            stdout=log,
            stderr=subprocess.STDOUT,
            env=child_env,
            start_new_session=sys.platform != "win32",
        )
        try:
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise RuntimeError(f"Server exited:\n{log_path.read_text()}")
                urls = re.findall(
                    r"Web UI: (http://127\.0\.0\.1:\d+/)", log_path.read_text()
                )
                if urls:
                    url = urls[-1]
                    try:
                        with LOOPBACK_OPENER.open(url, timeout=5) as response:
                            if (
                                response.status == 200
                                and b"<html" in response.read().lower()
                            ):
                                print(
                                    "Smoke passed: GitHelper Web UI returned HTTP 200."
                                )
                                smoke_url = url
                                return
                    except (OSError, http.client.HTTPException):
                        pass
                time.sleep(0.2)
            raise RuntimeError(f"Server did not become ready:\n{log_path.read_text()}")
        finally:
            if sys.platform == "win32":
                subprocess.run(
                    ["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                    capture_output=True,
                    check=False,
                )
            else:
                try:
                    safe_killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                if sys.platform != "win32":
                    safe_killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
                process.wait()
            if smoke_url:
                port = urllib.parse.urlsplit(smoke_url).port
                deadline = time.monotonic() + 5
                timed_out = False
                while time.monotonic() < deadline:
                    connection = http.client.HTTPConnection(
                        "127.0.0.1", port, timeout=1
                    )
                    try:
                        try:
                            connection.connect()
                        except OSError as error:
                            if error.errno == errno.ECONNREFUSED:
                                break
                            if isinstance(error, TimeoutError):
                                timed_out = True
                            raise
                        timed_out = False
                        connection.request("GET", "/")
                        connection.getresponse().close()
                    except (OSError, http.client.HTTPException):
                        pass
                    finally:
                        connection.close()
                    time.sleep(0.1)
                else:
                    # Windows can time out even on a closed port. Retry for the
                    # whole grace period, never treating a timeout as shutdown
                    # unless its last handshake attempt also timed out.
                    if not (os.name == "nt" and timed_out):
                        raise RuntimeError(
                            "Development server remained alive after cleanup."
                        )


DAEMON_GO_MOD = REPO_ROOT / "daemon" / "go.mod"

GoVersionTuple = tuple[int, int, int, int, int, int]
_GO_PRERELEASE_RANK = {"alpha": 1, "beta": 2, "rc": 3}
_GO_VERSION_CORE = r"(\d+)\.(\d+)(?:\.(\d+))?(?:-?(alpha|beta|rc)(\d+))?"
_GO_VERSION_TUPLE_RE = re.compile(rf"^(?:go)?{_GO_VERSION_CORE}$", re.IGNORECASE)
_GO_VERSION_OUTPUT_RE = re.compile(rf"\bgo({_GO_VERSION_CORE})(?=\s|$)", re.IGNORECASE)


def _build_go_version_tuple(
    major: str,
    minor: str,
    patch: str | None,
    prerelease_tag: str | None,
    prerelease_num: str | None,
) -> GoVersionTuple:
    if prerelease_tag is None:
        return (int(major), int(minor), int(patch or 0), 1, 0, 0)
    return (
        int(major),
        int(minor),
        int(patch or 0),
        0,
        _GO_PRERELEASE_RANK[prerelease_tag.lower()],
        int(prerelease_num or 0),
    )


def parse_go_version_tuple(text: str) -> GoVersionTuple | None:
    """Parse a Go version string into (major, minor, patch, is_final, prerelease_rank, prerelease_num).

    Final releases have is_final=1; prereleases have is_final=0 with alpha < beta < rc,
    matching go.dev/doc/toolchain#version ordering (e.g. go1.27beta1 < go1.27rc1 < go1.27.0).
    """
    match = _GO_VERSION_TUPLE_RE.match(text.strip())
    if not match:
        return None
    return _build_go_version_tuple(
        match.group(1),
        match.group(2),
        match.group(3),
        match.group(4),
        match.group(5),
    )


def read_required_go_version(
    go_mod_path: Path = DAEMON_GO_MOD,
) -> tuple[str, GoVersionTuple] | None:
    """Return (raw_version, version_tuple) declared in daemon/go.mod."""
    try:
        content = go_mod_path.read_text(encoding="utf-8")
    except OSError:
        return None
    match = re.search(r"^go\s+(\S+)", content, re.MULTILINE)
    if not match:
        return None
    raw_version = match.group(1)
    parsed = parse_go_version_tuple(raw_version)
    if parsed is None:
        return None
    return (raw_version, parsed)


def parse_go_version(output: str) -> tuple[str, GoVersionTuple] | None:
    """Parse `go version` output into (raw_version, version_tuple)."""
    match = _GO_VERSION_OUTPUT_RE.search(output)
    if not match:
        return None
    return (
        match.group(1),
        _build_go_version_tuple(
            match.group(2),
            match.group(3),
            match.group(4),
            match.group(5),
            match.group(6),
        ),
    )


def pixi_dev_go_path(
    repo_root: Path = REPO_ROOT,
    platform_name: str | None = None,
) -> Path | None:
    """Return the repo-local Pixi dev Go executable if installed."""
    plat = sys.platform if platform_name is None else platform_name
    pixi_env = repo_root / ".pixi" / "envs" / "dev"
    candidates = (
        (
            pixi_env / "Library" / "bin" / "go.exe",
            pixi_env / "bin" / "go.exe",
            pixi_env / "go" / "bin" / "go.exe",
        )
        if plat == "win32"
        else (pixi_env / "bin" / "go",)
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def probe_go_version(
    executable: str,
    *,
    clear_goroot: bool = False,
) -> tuple[str, GoVersionTuple, str] | None:
    """Run `<executable> version` and parse its Go version tuple."""
    env: dict[str, str] | None = None
    if clear_goroot:
        env = {
            key: value for key, value in os.environ.items() if key.lower() != "goroot"
        }
    try:
        result = subprocess.run(
            [executable, "version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=15,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    output = result.stdout.strip()
    parsed = parse_go_version(output)
    if parsed is None:
        return None
    return parsed[0], parsed[1], output


def prebuilt_daemon_path() -> Path | None:
    configured = os.environ.get("WGSEXTRACTD_BIN", "").strip()
    if configured:
        candidate = Path(configured)
        return candidate if candidate.is_file() else None
    exe = "wgsextractd.exe" if sys.platform == "win32" else "wgsextractd"
    for candidate in (
        ROOT.parent / "daemon" / exe,
        ROOT.parent / "out" / exe,
    ):
        if candidate.is_file():
            return candidate
    return None


def ensure_daemon_runtime(
    *,
    repo_root: Path = REPO_ROOT,
    go_mod_path: Path | None = None,
) -> Path | None:
    """Return a prebuilt fallback only when no suitable Go is available.

    Verify either Go (matching daemon/go.mod) or a prebuilt wgsextractd binary
    is available.
    """
    resolved_go_mod = (
        go_mod_path if go_mod_path is not None else repo_root / "daemon" / "go.mod"
    )
    required = read_required_go_version(resolved_go_mod)

    candidates: list[tuple[str, bool]] = []
    path_go = shutil.which("go")
    if path_go:
        candidates.append((path_go, False))
    pixi_go = pixi_dev_go_path(repo_root)
    if pixi_go is not None:
        pixi_str = str(pixi_go)
        same_as_path = False
        if path_go:
            try:
                same_as_path = Path(path_go).resolve() == pixi_go.resolve()
            except OSError:
                same_as_path = path_go == pixi_str
        if not same_as_path:
            candidates.append((pixi_str, True))

    too_old: list[tuple[str, str]] = []
    for executable, clear_goroot in candidates:
        probed = probe_go_version(executable, clear_goroot=clear_goroot)
        if probed is None:
            continue
        found_str, found_tuple, output = probed
        if required is None or found_tuple >= required[1]:
            print(f"+ {executable} version", flush=True)
            print(output, flush=True)
            return
        too_old.append((executable, found_str))

    if (prebuilt := prebuilt_daemon_path()) is not None:
        return prebuilt

    requirement = (
        f"Go {required[0]} or newer (per daemon/go.mod)"
        if required is not None
        else "Go"
    )
    remediation = (
        "Run `pixi install -e dev` at the repository root (detected automatically), "
        "install Go from https://go.dev/dl/, or set WGSEXTRACTD_BIN to a prebuilt "
        "wgsextractd binary, then rerun setup."
    )
    if too_old:
        found_desc = ", ".join(f"Go {version} ({exe})" for exe, version in too_old)
        raise RuntimeError(
            f"{found_desc} is too old to build wgsextractd; "
            f"{requirement} is required. {remediation}"
        )
    raise RuntimeError(
        f"{requirement} is required to build wgsextractd for the dev server and "
        f"smoke test. {remediation}"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skip-smoke", action="store_true")
    parser.add_argument(
        "--web-only",
        action="store_true",
        help="Do not require desktop system prerequisites.",
    )
    parser.add_argument(
        "--retry-npm-crash",
        action="store_true",
        help=(
            "CI-only: retry npm ci once on Windows STATUS_STACK_BUFFER_OVERRUN "
            "(0xC0000409)."
        ),
    )
    args = parser.parse_args()
    os.chdir(ROOT)
    for tool in ("uv", "node", "npm", "cargo", "rustc"):
        run(tool, "--version")
    run(sys.executable, "--version")
    prebuilt_daemon = None
    if not args.skip_smoke:
        prebuilt_daemon = ensure_daemon_runtime()
    missing = desktop_prerequisites()
    for instruction in missing:
        print(f"Manual prerequisite (setup never elevates): {instruction}", flush=True)
    run_npm_ci("app", retry_on_windows_crash=args.retry_npm_crash)
    run_npm_ci("next", "--ignore-scripts", retry_on_windows_crash=args.retry_npm_crash)
    run(
        "cargo",
        "metadata",
        "--locked",
        "--no-deps",
        "--format-version",
        "1",
        "--manifest-path",
        "app/web/packagers/tauri/Cargo.toml",
    )
    if not args.skip_smoke:
        smoke(prebuilt_daemon=prebuilt_daemon)
    advice = compile_cache_advice(cargo_home(), ROOT.parent, sccache_config())
    if advice:
        print(advice)
    if not succeeds("gh", "auth", "status"):
        print("Advisory: install GitHub CLI and run 'gh auth login' to open PRs.")
    if not any(shutil.which(tool) for tool in ("copilot", "claude", "codex")):
        print(
            "Advisory: optionally install/authenticate Copilot CLI, Claude Code, or Codex."
        )
    print(
        "No sibling wgsextract-cli is needed to develop the UI with examples/GitHelper. "
        "WGSExtract genome actions require its separately documented CLI/runtime setup."
    )
    if missing and not args.web_only:
        print(
            "Web setup succeeded; desktop prerequisites are missing. Install them and rerun, "
            "or use --web-only / -WebOnly for browser-only development."
        )
        return 1
    print(
        "Developer setup complete. Next: make dev BUNDLE=examples/GitHelper "
        "(Windows: powershell -ExecutionPolicy Bypass -File .\\make.ps1 dev BUNDLE=examples/GitHelper)."
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (subprocess.CalledProcessError, RuntimeError) as error:
        print(f"Setup failed: {error}", file=sys.stderr)
        raise SystemExit(1) from error

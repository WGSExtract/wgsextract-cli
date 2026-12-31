"""Unit and integration tests for ``wgsextract serve`` backed by ``wgsextractd``."""

from __future__ import annotations

import argparse
import contextlib
import http.client
import json
import os
import platform
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import psutil
import pytest

from tests.cli_helpers import get_cli_command
from tests.home_isolation import isolated_home_env, state_directory_setting
from tests.server_contract_validation import validate
from tests.vep_pgs_helpers import bgzf_block
from wgsextract_cli.cli import parser
from wgsextract_cli.commands import serve as serve_cmd
from wgsextract_cli.core.bgzf import regular_file_identity
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.utils import UsageError

ROOT = Path(__file__).resolve().parents[1]
DAEMON_DIR = ROOT / "daemon"


def _detect_readonly_gomodcache() -> str | None:
    explicit = os.environ.get("GOMODCACHE")
    if explicit:
        return explicit
    gopath = os.environ.get("GOPATH")
    if gopath:
        return str(Path(gopath.split(os.pathsep)[0]) / "pkg" / "mod")
    host_home = os.environ.get("HOME") or os.environ.get("USERPROFILE")
    if host_home:
        candidate = Path(host_home) / "go" / "pkg" / "mod"
        if candidate.is_dir():
            return str(candidate)
    return None


# Capture only the read-only module cache path before pytest isolates HOME;
# build outputs always write into the run-scoped GOCACHE under tmp_path_factory.
_READONLY_GOMODCACHE: str | None = _detect_readonly_gomodcache()
_PREPARED_DAEMON_ENVS = ("WGSEXTRACTD_BIN", "WGSE_DAEMON_BIN")


def _parse_serve(argv: list[str]) -> argparse.Namespace:
    args, _ = parser.parse_args(*parser.build_parser(lazy=True), ["serve", *argv])
    return args


def _make_executable(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"#!/bin/sh\nexit 0\n")
    if sys.platform != "win32":
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _http_request_raw(
    base_url: str,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    parsed = urlsplit(base_url)
    conn = http.client.HTTPConnection(
        parsed.hostname or "127.0.0.1", parsed.port or 80, timeout=10
    )
    try:
        req_headers = dict(headers or {})
        raw_body: bytes | None = None
        if body is not None:
            raw_body = json.dumps(body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
            req_headers["Content-Length"] = str(len(raw_body))
        conn.request(method, path, body=raw_body, headers=req_headers)
        resp = conn.getresponse()
        payload = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, payload
    finally:
        conn.close()


def _http_request(
    base_url: str,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    status, _headers, payload = _http_request_raw(
        base_url, method, path, headers=headers, body=body
    )
    data = json.loads(payload.decode("utf-8")) if payload else {}
    return status, data


class ServeProcess(subprocess.Popen[str]):
    def __init__(self, *args: Any, stderr_log: Path, **kwargs: Any) -> None:
        self.stderr_log = stderr_log
        super().__init__(*args, **kwargs)


def _spawn_serve(
    config: Path,
    serve_args: list[str],
    *,
    tmp_path: Path,
    binary: Path | None = None,
) -> ServeProcess:
    env = {
        **os.environ,
        **isolated_home_env(tmp_path / "home"),
    }
    if binary is not None:
        env["PATH"] = f"{binary.parent}{os.pathsep}{os.environ.get('PATH', '')}"
    creationflags = (
        getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        if sys.platform == "win32"
        else 0
    )
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        prefix="serve-stderr-",
        suffix=".log",
        dir=tmp_path,
        delete=False,
    ) as diagnostics:
        return ServeProcess(
            [
                *get_cli_command(),
                "--config",
                str(config),
                "serve",
                *serve_args,
            ],
            stdout=subprocess.PIPE,
            stderr=diagnostics,
            stderr_log=Path(diagnostics.name),
            text=True,
            encoding="utf-8",
            env=env,
            creationflags=creationflags,
        )


def _signal_stop_serve(proc: subprocess.Popen[str]) -> None:
    if sys.platform == "win32":
        proc.send_signal(signal.CTRL_BREAK_EVENT)
    else:
        proc.send_signal(signal.SIGTERM)


def _stop_serve_gracefully(proc: subprocess.Popen[str]) -> int:
    _signal_stop_serve(proc)
    return proc.wait(timeout=15)


def _read_ready_json(proc: ServeProcess, *, timeout: float = 15) -> dict[str, Any]:
    assert proc.stdout is not None
    timed_out = threading.Event()

    def expire():
        timed_out.set()
        proc.kill()

    watchdog = threading.Timer(timeout, expire)
    watchdog.start()
    try:
        ready_line = proc.stdout.readline()
    finally:
        watchdog.cancel()
        watchdog.join()
    assert not timed_out.is_set(), (
        f"serve did not become ready within {timeout:g} seconds: "
        + proc.stderr_log.read_text(encoding="utf-8")
    )
    assert ready_line, (
        f"serve exited early (rc={proc.poll()}): "
        + proc.stderr_log.read_text(encoding="utf-8")
    )
    data = json.loads(ready_line)
    assert isinstance(data, dict)
    return data


@pytest.fixture(scope="module")
def wgsextractd_binary(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Use a prepared ``WGSEXTRACTD_BIN``/``WGSE_DAEMON_BIN`` or compile
    ``./cmd/wgsextractd`` once per pytest session.

    Compile failures fail the test instead of silently falling back to an unrelated
    binary on PATH; only an absent toolchain or unprepared offline module cache skips.
    """
    for env_key in _PREPARED_DAEMON_ENVS:
        prepared = os.environ.get(env_key, "").strip()
        if prepared:
            candidate = Path(prepared)
            if not candidate.is_file():
                pytest.fail(f"{env_key}={prepared!r} is not a file")
            return candidate

    from tests.vep_pgs_helpers import shared_basetemp_cache

    binary_name = "wgsextractd.exe" if sys.platform == "win32" else "wgsextractd"

    def _existing_session_binary() -> Path | None:
        # Reuse a binary already compiled in this same pytest session.
        for slot, marker in (
            ("serve-go-engine-bin", ".ready"),
            ("result-card-daemon", "complete"),
            ("server-lookups-daemon", None),
        ):
            slot_dir = shared_basetemp_cache(tmp_path_factory, slot)
            bin_path = slot_dir / binary_name
            if bin_path.is_file() and (marker is None or (slot_dir / marker).is_file()):
                return bin_path
        return None

    existing = _existing_session_binary()
    if existing is not None:
        return existing

    go_bin = shutil.which("go")
    if not go_bin or not (DAEMON_DIR / "go.mod").is_file():
        pytest.skip(
            "Go toolchain unavailable and WGSEXTRACTD_BIN/WGSE_DAEMON_BIN is not set"
        )

    cache_dir = shared_basetemp_cache(tmp_path_factory, "serve-go-engine-bin")
    cache_dir.mkdir(parents=True, exist_ok=True)
    dest = cache_dir / binary_name
    ready_marker = cache_dir / ".ready"

    with build_lock(str(cache_dir / ".build.lock")):
        existing = _existing_session_binary()
        if existing is not None:
            return existing
        staged = cache_dir / f".{binary_name}.{os.getpid()}.tmp"
        gocache = cache_dir / "gocache"
        gocache.mkdir(parents=True, exist_ok=True)

        def _run_go_build(
            *, goproxy: str, gomodcache: Path, mod_readonly: bool
        ) -> subprocess.CompletedProcess[str]:
            cmd = [
                go_bin,
                "build",
                "-trimpath",
                *(["-mod=readonly"] if mod_readonly else []),
                "-gcflags=all=-N -l",
                "-ldflags=-w -s",
                "-o",
                str(staged),
                "./cmd/wgsextractd",
            ]
            build_env = {
                **os.environ,
                "CGO_ENABLED": "0",
                "GOGC": "400",
                "GOPROXY": goproxy,
                "GOSUMDB": "off",
                "GOCACHE": str(gocache),
                "GOMODCACHE": str(gomodcache),
            }
            return subprocess.run(
                cmd,
                cwd=DAEMON_DIR,
                env=build_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )

        result: subprocess.CompletedProcess[str] | None = None
        used_goproxy = "off"
        # Fast path: read directly from an already-unpacked read-only GOMODCACHE
        # with GOPROXY=off and -mod=readonly (never writes to the host cache).
        if _READONLY_GOMODCACHE and Path(_READONLY_GOMODCACHE).is_dir():
            result = _run_go_build(
                goproxy="off",
                gomodcache=Path(_READONLY_GOMODCACHE),
                mod_readonly=True,
            )
            if result.returncode != 0 and "disabled by GOPROXY=off" in result.stderr:
                staged.unlink(missing_ok=True)
                download_dir = Path(_READONLY_GOMODCACHE) / "cache" / "download"
                if download_dir.is_dir():
                    used_goproxy = download_dir.resolve().as_uri()
                    local_modcache = cache_dir / "gomodcache"
                    local_modcache.mkdir(parents=True, exist_ok=True)
                    result = _run_go_build(
                        goproxy=used_goproxy,
                        gomodcache=local_modcache,
                        mod_readonly=False,
                    )
        else:
            local_modcache = cache_dir / "gomodcache"
            local_modcache.mkdir(parents=True, exist_ok=True)
            result = _run_go_build(
                goproxy="off",
                gomodcache=local_modcache,
                mod_readonly=False,
            )

        if result.returncode == 0 and staged.is_file():
            staged.replace(dest)
            ready_tmp = cache_dir / f".ready.{os.getpid()}.tmp"
            ready_tmp.write_bytes(b"ok\n")
            ready_tmp.replace(ready_marker)
            return dest
        staged.unlink(missing_ok=True)
        stderr = result.stderr.strip()
        if "disabled by GOPROXY=off" in stderr or (
            used_goproxy.startswith("file://")
            and "reading file://" in stderr
            and any(
                token in stderr.lower()
                for token in (
                    "no such file or directory",
                    "cannot find the file",
                    "cannot find the path",
                    "file does not exist",
                )
            )
        ):
            pytest.skip(f"Go module cache is not prepared offline: {stderr}")
        pytest.fail(
            f"go build ./cmd/wgsextractd failed (exit {result.returncode}):\n{stderr}"
        )


def test_serve_rejects_removed_engine_and_stdio_mcp_flags() -> None:
    default_args = _parse_serve([])
    assert not hasattr(default_args, "engine")

    with pytest.raises(SystemExit) as exc:
        _parse_serve(["--engine", "go"])
    assert exc.value.code == 2

    with pytest.raises(SystemExit) as exc:
        _parse_serve(["--engine", "python"])
    assert exc.value.code == 2

    with pytest.raises(SystemExit) as exc:
        _parse_serve(["--mcp-transport", "stdio"])
    assert exc.value.code == 2

    http_mcp = _parse_serve(["--mcp"])
    assert http_mcp.mcp is True
    assert serve_cmd._mcp_transport(http_mcp) == "http"


def test_find_wgsextractd_supports_env_override_and_dev_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_python = tmp_path / "venv" / "bin" / "python"
    fake_python.parent.mkdir(parents=True)
    fake_python.write_text("", encoding="utf-8")
    binary_name = "wgsextractd.exe" if sys.platform == "win32" else "wgsextractd"

    monkeypatch.setattr(os, "get_exec_path", lambda: [])
    dev_dir = tmp_path / "checkout" / "daemon"
    assert serve_cmd.find_wgsextractd(fake_python, checkout_dirs=(dev_dir,)) is None

    # Dev checkout binary is discovered automatically when present.
    dev_bin = _make_executable(dev_dir / binary_name)
    assert serve_cmd.find_wgsextractd(fake_python, checkout_dirs=(dev_dir,)) == dev_bin

    # Explicit PATH takes precedence over the dev checkout fallback.
    override_dir = tmp_path / "override"
    override_bin = _make_executable(override_dir / binary_name)
    monkeypatch.setattr(os, "get_exec_path", lambda: [str(override_dir)])
    assert (
        serve_cmd.find_wgsextractd(fake_python, checkout_dirs=(dev_dir,))
        == override_bin
    )


def test_find_wgsextractd_prefers_python_env_and_avoids_windows_cwd_and_scripts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_python = tmp_path / "venv" / "bin" / "python"
    fake_python.parent.mkdir(parents=True)
    fake_python.write_text("", encoding="utf-8")

    path_dir = tmp_path / "pathbin"
    binary_name = "wgsextractd.exe" if sys.platform == "win32" else "wgsextractd"
    on_path = _make_executable(path_dir / binary_name)
    monkeypatch.setattr(os, "get_exec_path", lambda: [str(path_dir)])
    assert serve_cmd.find_wgsextractd(fake_python, checkout_dirs=()) == on_path

    # Installed Python environment binary takes precedence over PATH.
    # On case-insensitive macOS APFS, venv/Scripts and venv/scripts resolve to the same file.
    sibling = _make_executable(tmp_path / "venv" / "scripts" / binary_name)
    found_sibling = serve_cmd.find_wgsextractd(fake_python, checkout_dirs=())
    assert found_sibling is not None and found_sibling.samefile(sibling)

    bin_sibling = _make_executable(tmp_path / "venv" / "bin" / binary_name)
    assert serve_cmd.find_wgsextractd(fake_python, checkout_dirs=()) == bin_sibling

    # Simulated Windows lookup: never picks CWD files, relative PATH dirs, or .bat/.cmd scripts.
    win_cwd = tmp_path / "cwd"
    win_cwd.mkdir()
    (win_cwd / "wgsextractd.exe").write_bytes(b"cwd-exe")
    (win_cwd / "wgsextractd.bat").write_bytes(b"@echo off\n")
    monkeypatch.chdir(win_cwd)
    monkeypatch.setattr(sys, "platform", "win32")

    win_python = tmp_path / "winvenv" / "python.exe"
    win_python.parent.mkdir(parents=True)
    win_python.write_bytes(b"")

    script_only_path = tmp_path / "scriptpath"
    script_only_path.mkdir()
    (script_only_path / "wgsextractd.bat").write_bytes(b"@echo off\n")
    (script_only_path / "wgsextractd.cmd").write_bytes(b"@echo off\n")
    monkeypatch.setattr(
        os, "get_exec_path", lambda: ["", ".", "relative-dir", str(script_only_path)]
    )
    assert serve_cmd.find_wgsextractd(win_python, checkout_dirs=()) is None

    # Exact wgsextractd.exe in an explicit absolute PATH dir is found.
    win_path = tmp_path / "winpath"
    win_path.mkdir()
    win_exe = win_path / "wgsextractd.exe"
    win_exe.write_bytes(b"MZ")
    monkeypatch.setattr(os, "get_exec_path", lambda: [".", f'"{win_path}"'])
    assert serve_cmd.find_wgsextractd(win_python, checkout_dirs=()) == win_exe

    # Installed Python Scripts/wgsextractd.exe wins over PATH.
    installed_win_exe = tmp_path / "winvenv" / "Scripts" / "wgsextractd.exe"
    installed_win_exe.parent.mkdir(parents=True)
    installed_win_exe.write_bytes(b"MZ")
    assert serve_cmd.find_wgsextractd(win_python, checkout_dirs=()) == installed_win_exe


def test_build_go_daemon_command_http_and_mcp_modes(tmp_path: Path) -> None:
    binary = tmp_path / "wgsextractd"
    jobs_dir = tmp_path / "state" / "jobs"
    registry = tmp_path / "state" / "library.json"
    config_path = tmp_path / "config.toml"
    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    mygenomes = tmp_path / "mygenomes"
    workspace = tmp_path / "workspace"
    mcp_disc = tmp_path / "private" / "mcp.json"

    http_cmd = serve_cmd.build_go_daemon_command(
        binary,
        host="127.0.0.1",
        port=8765,
        jobs_dir=jobs_dir,
        library_registry=registry,
        config_path=config_path,
        allowed_roots=[root_a, root_b, root_a],
        browse_roots=[root_a, root_a],
        python_executable="/opt/venv/bin/python",
        mygenomes_root=mygenomes,
        workspace_dir=workspace,
        max_jobs=3,
        max_downloads=5,
        history_min_jobs=200,
        history_max_bytes=128 * 1024 * 1024,
        allow_destructive=True,
        viewer_files=True,
        mcp=False,
    )
    assert http_cmd[0] == str(binary)
    assert "--cli-only" in http_cmd
    assert "--watch-parent-stdin" in http_cmd
    assert "--native-jobs" in http_cmd
    assert "--native-library" in http_cmd
    assert "--allow-destructive" in http_cmd
    assert "--viewer-files" in http_cmd
    assert "--mcp" not in http_cmd
    pairs = list(zip(http_cmd, http_cmd[1:], strict=False))
    assert ("--host", "127.0.0.1") in pairs
    assert ("--port", "8765") in pairs
    assert ("--jobs-dir", str(jobs_dir)) in pairs
    assert ("--library-registry", str(registry)) in pairs
    assert ("--max-jobs", "3") in pairs
    assert ("--max-downloads", "5") in pairs
    assert ("--job-history-min-jobs", "200") in pairs
    assert ("--job-history-max-bytes", str(128 * 1024 * 1024)) in pairs
    assert ("--mygenomes-dir", str(mygenomes)) in pairs
    assert [http_cmd[i + 1] for i, t in enumerate(http_cmd) if t == "--allow"] == [
        str(root_a),
        str(root_b),
    ]
    assert [
        http_cmd[i + 1] for i, t in enumerate(http_cmd) if t == "--browse-allow"
    ] == [str(root_a)]

    # MCP mode MUST NOT open persistent HTTP job history or library routes.
    mcp_cmd = serve_cmd.build_go_daemon_command(
        binary,
        host="127.0.0.1",
        port=8766,
        jobs_dir=None,
        library_registry=None,
        config_path=config_path,
        allowed_roots=[root_a],
        python_executable="/opt/venv/bin/python",
        workspace_dir=workspace,
        max_jobs=2,
        max_downloads=4,
        mcp=True,
        mcp_allow_jobs=True,
        mcp_discovery_file=mcp_disc,
    )
    assert "--cli-only" in mcp_cmd
    assert "--watch-parent-stdin" in mcp_cmd
    assert "--mcp" in mcp_cmd
    assert "--mcp-allow-jobs" in mcp_cmd
    assert ("--mcp-discovery-file", str(mcp_disc)) in list(
        zip(mcp_cmd, mcp_cmd[1:], strict=False)
    )
    for forbidden in (
        "--native-jobs",
        "--jobs-dir",
        "--native-library",
        "--library-registry",
        "--browse-allow",
        "--job-history-min-jobs",
        "--job-history-max-bytes",
        "--viewer-files",
    ):
        assert forbidden not in mcp_cmd


def test_serve_missing_binary_raises_usage_error_with_build_hint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setattr(serve_cmd, "find_wgsextractd", lambda *a, **kw: None)
    args = _parse_serve(["--allow", str(work), "--ready-json"])

    with pytest.raises(UsageError) as exc:
        serve_cmd.run(args)

    assert "scripts/build_daemon_wheels.py" in str(exc.value)
    ready_error = json.loads(capsys.readouterr().out)
    assert "scripts/build_daemon_wheels.py" in ready_error["error"]["message"]


def test_serve_rejects_non_loopback_and_saved_public_url_before_spawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    fake_bin = _make_executable(tmp_path / "wgsextractd")
    monkeypatch.setattr(serve_cmd, "find_wgsextractd", lambda *a, **kw: fake_bin)
    spawned = False

    def _fail_spawn(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal spawned
        spawned = True
        raise AssertionError("wgsextractd must not be spawned on invalid listener")

    monkeypatch.setattr(subprocess, "Popen", _fail_spawn)

    with pytest.raises(UsageError, match="loopback"):
        serve_cmd.run(_parse_serve(["--listen", "0.0.0.0:0", "--allow", str(work)]))
    assert not spawned

    from wgsextract_cli.core import config as cli_config

    monkeypatch.setitem(
        cli_config.settings,
        "server",
        {"public_url": "https://genomes.example"},
    )
    with pytest.raises(UsageError, match="public_url"):
        serve_cmd.run(_parse_serve(["--allow", str(work)]))
    assert not spawned


def test_serve_go_cleans_discovery_if_ready_json_stdout_flush_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    fake_bin = _make_executable(tmp_path / "wgsextractd")
    monkeypatch.setattr(serve_cmd, "find_wgsextractd", lambda *a, **kw: fake_bin)
    from wgsextract_cli.core.last_run import state_directory

    discovery = state_directory() / "server" / "server.json"

    class _DummyProc:
        pid = 999999
        stdin = None

        def poll(self) -> int | None:
            return None

        def terminate(self) -> None:
            pass

        def wait(self, timeout: float | None = None) -> int:
            return 0

        def kill(self) -> None:
            pass

    def _fake_popen(*_args: Any, **kwargs: Any) -> _DummyProc:
        port_file = Path(kwargs["env"]["GFC_PORT_FILE"])
        port_file.write_text("41234\n", encoding="utf-8")
        return _DummyProc()

    monkeypatch.setattr(subprocess, "Popen", _fake_popen)

    class _BrokenStdout:
        def write(self, _text: str) -> int:
            raise BrokenPipeError("broken stdout pipe")

        def flush(self) -> None:
            raise BrokenPipeError("broken stdout pipe")

    monkeypatch.setattr(sys, "stdout", _BrokenStdout())

    with pytest.raises(BrokenPipeError):
        serve_cmd.run(
            _parse_serve(["--allow", str(work), "--port", "0", "--ready-json"])
        )

    assert not discovery.exists()


def test_unchanged_bearer_cli_client_works_against_default_serve(
    tmp_path: Path, wgsextractd_binary: Path
) -> None:
    work = tmp_path / "allowed"
    work.mkdir()
    state_dir = tmp_path / "state"
    config = tmp_path / "config.toml"
    # Even with desktop remote_access enabled in config.toml, CLI serve mode
    # must never start a desktop remote listener or expose desktop admin routes.
    config.write_text(
        state_directory_setting(tmp_path)
        + "\n[remote_access]\nenabled = true\nport = 0\n",
        encoding="utf-8",
    )

    proc = _spawn_serve(
        config,
        [
            "--allow",
            str(work),
            "--allow-destructive",
            "--port",
            "0",
            "--ready-json",
        ],
        tmp_path=tmp_path,
        binary=wgsextractd_binary,
    )
    discovery = state_dir / "server" / "server.json"
    try:
        info = _read_ready_json(proc)
        assert info["url"].startswith("http://127.0.0.1:")
        assert info["url"].endswith("/v1")
        assert len(info["token"]) >= 32
        assert discovery.is_file()
        assert json.loads(discovery.read_text(encoding="utf-8")) == info
        if sys.platform != "win32":
            assert discovery.stat().st_mode & 0o777 == 0o600

        base_url = info["url"].removesuffix("/v1")
        # Unchanged CLI client contract: unauthenticated /v1/health, Bearer auth everywhere else.
        health_status, health_doc = _http_request(base_url, "GET", "/v1/health")
        assert (health_status, health_doc.get("ok")) == (200, True)

        unauth_status, unauth_hdrs, _ = _http_request_raw(base_url, "GET", "/v1/jobs")
        assert unauth_status == 401
        assert unauth_hdrs.get("www-authenticate") == "Bearer"

        bearer_headers = {"Authorization": f"Bearer {info['token']}"}
        root_status, root_doc = _http_request(
            base_url, "GET", "/v1", headers=bearer_headers
        )
        assert root_status == 200 and root_doc.get("name") == "wgsextract"

        jobs_status, jobs_doc = _http_request(
            base_url, "GET", "/v1/jobs", headers=bearer_headers
        )
        assert jobs_status == 200 and "jobs" in jobs_doc

        lib_status, lib_doc = _http_request(
            base_url, "GET", "/v1/library", headers=bearer_headers
        )
        assert lib_status == 200 and "people" in lib_doc

        # Go CLI-only profile rejects desktop X-GFC-Token header and returns 404 on
        # all desktop settings, remote-access, config, and shutdown routes.
        desktop_hdr = {"X-GFC-Token": info["token"]}
        gfc_status, _ = _http_request(base_url, "GET", "/v1/jobs", headers=desktop_hdr)
        assert gfc_status == 401

        for method, path, body in (
            ("POST", "/api/next/settings/allowed-roots", {"add": [str(tmp_path)]}),
            ("POST", "/api/remote-access/config", {"enabled": True}),
            ("GET", "/api/remote-access/status", None),
            ("POST", "/api/config/save", {}),
            ("POST", "/api/shutdown", {}),
            ("GET", "/", None),
        ):
            for hdr in (bearer_headers, desktop_hdr):
                st, _, _ = _http_request_raw(
                    base_url, method, path, headers=hdr, body=body
                )
                assert st == 404, f"{method} {path} returned {st}, want 404"

        # Capabilities advertised for standalone operations supported by wgsextractd.
        assert info.get("client_job_ids") is True
        assert info.get("concurrent_job_events") is True
        assert info.get("destructive_allowed") is True
        assert info.get("offline_job_rerun") is True
        assert info.get("guarded_job_rerun") is True
        assert info.get("guarded_public_download") is True
        assert info.get("reference_removal") is True

        assert _stop_serve_gracefully(proc) == 0
        assert not discovery.exists()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_serve_engine_go_separates_browse_roots_preserves_trailing_space_and_viewer_files(
    tmp_path: Path, wgsextractd_binary: Path
) -> None:
    op_only_outdir = tmp_path / "configured-outdir"
    op_only_outdir.mkdir()

    if sys.platform != "win32":
        explicit_dir = tmp_path / "data "
        sibling_dir = tmp_path / "data"
        explicit_dir.mkdir()
        sibling_dir.mkdir()
    else:
        explicit_dir = tmp_path / "allowed"
        sibling_dir = tmp_path / "outside"
        explicit_dir.mkdir()
        sibling_dir.mkdir()

    allowed_file = explicit_dir / "allowed.txt"
    allowed_file.write_bytes(b"0123456789abcdef")
    denied_file = sibling_dir / "denied.txt"
    denied_file.write_bytes(b"secret-outside")

    config = tmp_path / "config.toml"
    config.write_text(
        state_directory_setting(tmp_path)
        + f"\noutput_directory = {json.dumps(str(op_only_outdir))}\n"
        + "[server]\nviewer_files = true\n",
        encoding="utf-8",
    )

    proc = _spawn_serve(
        config,
        ["--allow", str(explicit_dir), "--port", "0", "--ready-json"],
        tmp_path=tmp_path,
        binary=wgsextractd_binary,
    )
    try:
        info = _read_ready_json(proc)
        base_url = info["url"].removesuffix("/v1")
        headers = {"Authorization": f"Bearer {info['token']}"}

        # /v1/browse MUST expose ONLY explicit_dir, never op_only_outdir or sibling_dir.
        st, roots_doc = _http_request(base_url, "GET", "/v1/browse", headers=headers)
        assert st == 200
        entries = roots_doc["entries"]
        assert len(entries) == 1
        assert entries[0]["name"] == explicit_dir.name

        root_id = entries[0]["root"]
        st, child_doc = _http_request(
            base_url,
            "GET",
            f"/v1/browse?root={root_id}&files=all",
            headers=headers,
        )
        assert st == 200
        assert [entry["name"] for entry in child_doc["entries"]] == ["allowed.txt"]

        # /v1/viewer-file MUST serve an allowed byte range and refuse the denied sibling.
        st, resp_hdrs, payload = _http_request_raw(
            base_url,
            "GET",
            f"/v1/viewer-file?path={quote(str(allowed_file), safe='')}",
            headers={**headers, "Range": "bytes=2-5"},
        )
        assert st == 206
        assert payload == b"2345"
        assert resp_hdrs.get("content-range") == "bytes 2-5/16"

        denied_st, _, _ = _http_request_raw(
            base_url,
            "GET",
            f"/v1/viewer-file?path={quote(str(denied_file), safe='')}",
            headers=headers,
        )
        assert denied_st == 403

        assert _stop_serve_gracefully(proc) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_serve_engine_go_honors_job_history_retention_flags(
    tmp_path: Path, wgsextractd_binary: Path
) -> None:
    record_payload = json.dumps(
        {
            "schema": "wgsextract.job/1",
            "id": "old-job-0001",
            "op": "inspect",
            "kind": "job",
            "status": "succeeded",
            "created": "2025-01-01T00:00:00Z",
            "finished": "2025-01-01T00:01:00Z",
            "params": {},
        }
    )

    def _prepare_case(name: str) -> tuple[Path, Path, Path, Path]:
        case_dir = tmp_path / name
        work = case_dir / "allowed"
        work.mkdir(parents=True)
        jobs_dir = case_dir / "state" / "server" / "jobs"
        jobs_dir.mkdir(parents=True)
        record_file = jobs_dir / "old-job-0001.json"
        record_file.write_bytes(record_payload.encode("utf-8"))
        config = case_dir / "config.toml"
        config.write_bytes(state_directory_setting(case_dir).encode("utf-8"))
        return case_dir, work, config, record_file

    keep_dir, keep_work, keep_config, keep_record = _prepare_case("keep")
    prune_dir, prune_work, prune_config, prune_record = _prepare_case("prune")

    # High --job-history-min-jobs protects history even with max-bytes=1, while
    # explicit --job-history-min-jobs 0 --job-history-max-bytes 0 prunes old jobs.
    def stop(proc):
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)
        if proc.stdout is not None:
            proc.stdout.close()

    with contextlib.ExitStack() as stack:
        proc_keep = _spawn_serve(
            keep_config,
            [
                "--allow",
                str(keep_work),
                "--job-history-min-jobs",
                "5",
                "--job-history-max-bytes",
                "1",
                "--port",
                "0",
                "--ready-json",
            ],
            tmp_path=keep_dir,
            binary=wgsextractd_binary,
        )
        stack.callback(stop, proc_keep)
        proc_prune = _spawn_serve(
            prune_config,
            [
                "--allow",
                str(prune_work),
                "--job-history-min-jobs",
                "0",
                "--job-history-max-bytes",
                "0",
                "--port",
                "0",
                "--ready-json",
            ],
            tmp_path=prune_dir,
            binary=wgsextractd_binary,
        )
        stack.callback(stop, proc_prune)
        info_keep = _read_ready_json(proc_keep)
        info_prune = _read_ready_json(proc_prune)

        st, hist = _http_request(
            info_keep["url"].removesuffix("/v1"),
            "GET",
            "/v1/job-history",
            headers={"Authorization": f"Bearer {info_keep['token']}"},
        )
        assert st == 200 and hist["jobs"] == 1
        assert keep_record.is_file()

        st, hist = _http_request(
            info_prune["url"].removesuffix("/v1"),
            "GET",
            "/v1/job-history",
            headers={"Authorization": f"Bearer {info_prune['token']}"},
        )
        assert st == 200 and hist["jobs"] == 0
        assert not prune_record.exists()

        _signal_stop_serve(proc_keep)
        _signal_stop_serve(proc_prune)
        assert proc_keep.wait(timeout=15) == 0
        assert proc_prune.wait(timeout=15) == 0


def test_serve_engine_go_mcp_coexists_with_http_and_preserves_newer_discovery(
    tmp_path: Path, wgsextractd_binary: Path
) -> None:
    work = tmp_path / "allowed"
    work.mkdir()
    state_dir = tmp_path / "state"
    jobs_dir = state_dir / "server" / "jobs"
    jobs_dir.mkdir(parents=True)
    record_file = jobs_dir / "persisted-job-1.json"
    original_record = json.dumps(
        {
            "schema": "wgsextract.job/1",
            "id": "persisted-job-1",
            "op": "inspect",
            "kind": "job",
            "status": "succeeded",
            "created": "2025-01-01T00:00:00Z",
            "finished": "2025-01-01T00:01:00Z",
            "params": {},
        }
    )
    record_file.write_text(original_record, encoding="utf-8")

    config = tmp_path / "config.toml"
    config.write_text(state_directory_setting(tmp_path), encoding="utf-8")
    mcp_discovery = state_dir / "server" / "mcp.json"

    http_proc = _spawn_serve(
        config,
        ["--allow", str(work), "--port", "0", "--ready-json"],
        tmp_path=tmp_path,
        binary=wgsextractd_binary,
    )
    mcp1: subprocess.Popen[str] | None = None
    mcp2: subprocess.Popen[str] | None = None
    try:
        _read_ready_json(http_proc)

        # Read-only MCP starts cleanly alongside an active HTTP server holding owner.guard.
        # Plain --mcp defaults to streamable HTTP without needing --mcp-transport.
        mcp1 = _spawn_serve(
            config,
            [
                "--mcp",
                "--allow",
                str(work),
                "--port",
                "0",
                "--ready-json",
            ],
            tmp_path=tmp_path,
            binary=wgsextractd_binary,
        )
        info1 = _read_ready_json(mcp1)
        assert info1["url"].startswith("http://127.0.0.1:")
        assert info1["url"].endswith("/mcp")
        assert info1["pid"] == mcp1.pid
        assert json.loads(mcp_discovery.read_text(encoding="utf-8")) == info1
        if sys.platform != "win32":
            assert mcp_discovery.stat().st_mode & 0o777 == 0o600

        # Launch second MCP session concurrently with its own private home and
        # --allow root, sharing only the configured discovery state directory.
        mcp2_dir = tmp_path / "mcp2"
        mcp2_work = mcp2_dir / "allowed"
        mcp2_work.mkdir(parents=True)
        mcp2 = _spawn_serve(
            config,
            [
                "--mcp-transport",
                "http",
                "--allow",
                str(mcp2_work),
                "--port",
                "0",
                "--ready-json",
            ],
            tmp_path=mcp2_dir,
            binary=wgsextractd_binary,
        )

        base1 = info1["url"].removesuffix("/mcp")
        st, reply = _http_request(
            base1,
            "POST",
            "/mcp",
            headers={
                "Authorization": f"Bearer {info1['token']}",
                "Accept": "application/json, text/event-stream",
            },
            body={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest", "version": "1.0"},
                },
            },
        )
        assert st == 200 and reply.get("jsonrpc") == "2.0" and "result" in reply

        # Pure MCP profile must not expose /v1 or /api/* routes.
        v1_st, _, _ = _http_request_raw(
            base1,
            "GET",
            "/v1/jobs",
            headers={"Authorization": f"Bearer {info1['token']}"},
        )
        assert v1_st == 404

        # Second MCP session replaces shared mcp.json; stopping session 1 must NOT delete it.
        info2 = _read_ready_json(mcp2)
        assert info2["pid"] == mcp2.pid
        assert json.loads(mcp_discovery.read_text(encoding="utf-8")) == info2

        assert _stop_serve_gracefully(mcp1) == 0
        assert mcp_discovery.is_file()
        assert json.loads(mcp_discovery.read_text(encoding="utf-8")) == info2

        assert _stop_serve_gracefully(mcp2) == 0
        assert not mcp_discovery.exists()

        # Persistent HTTP job history was never altered by MCP sessions.
        assert record_file.read_text(encoding="utf-8") == original_record
        assert _stop_serve_gracefully(http_proc) == 0
    finally:
        for proc in (mcp1, mcp2, http_proc):
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)


def test_serve_engine_go_forced_parent_death_stops_daemon(
    tmp_path: Path, wgsextractd_binary: Path
) -> None:
    work = tmp_path / "allowed"
    work.mkdir()
    config = tmp_path / "config.toml"
    config.write_text(state_directory_setting(tmp_path), encoding="utf-8")

    proc = _spawn_serve(
        config,
        ["--allow", str(work), "--port", "0", "--ready-json"],
        tmp_path=tmp_path,
        binary=wgsextractd_binary,
    )
    daemon_children: list[psutil.Process] = []
    try:
        _read_ready_json(proc)
        wrapper = psutil.Process(proc.pid)
        daemon_children = [
            child
            for child in wrapper.children(recursive=True)
            if "wgsextractd" in child.name().lower()
        ]
        assert daemon_children, "expected wgsextractd child process under wrapper"

        # Forcibly kill the Python wrapper without running its finally cleanup.
        proc.kill()
        proc.wait(timeout=5)

        def _child_alive(child: psutil.Process) -> bool:
            with contextlib.suppress(psutil.NoSuchProcess):
                return bool(
                    child.is_running() and child.status() != psutil.STATUS_ZOMBIE
                )
            return False

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            alive = [child for child in daemon_children if _child_alive(child)]
            if not alive:
                break
            time.sleep(0.01)
        else:
            pytest.fail(
                f"wgsextractd survived forced parent death: {[c.pid for c in alive]}"
            )
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        for child in daemon_children:
            with contextlib.suppress(psutil.NoSuchProcess):
                if child.is_running():
                    child.kill()


def test_serve_engine_go_library_scan_import_and_suggest_e2e(
    tmp_path: Path, wgsextractd_binary: Path
) -> None:
    mygenomes = tmp_path / "mygenomes"
    intake = tmp_path / "intake"
    outside = tmp_path / "outside"
    for folder in (mygenomes, intake / "Alice", outside):
        folder.mkdir(parents=True)
    vcf = intake / "Alice" / "alice.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=1,length=1000>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tALICE\n"
        "1\t10\t.\tA\tG\t.\tPASS\t.\tGT\t0/1\n",
        encoding="utf-8",
    )
    config = tmp_path / "config.toml"
    config.write_text(
        state_directory_setting(tmp_path)
        + f"mygenomes_library = {json.dumps(str(mygenomes))}\n",
        encoding="utf-8",
    )

    proc = _spawn_serve(
        config,
        [
            "--allow",
            str(mygenomes),
            "--allow",
            str(intake),
            "--port",
            "0",
            "--ready-json",
        ],
        tmp_path=tmp_path,
        binary=wgsextractd_binary,
    )
    try:
        info = _read_ready_json(proc)
        base_url = info["url"].removesuffix("/v1")
        hdr = {"Authorization": f"Bearer {info['token']}"}

        # Start deep scan first (202 async) so its background worker overlaps
        # with the unallowed-path refusal, quick scan, suggest cancel, and library read.
        st, started = _http_request(
            base_url,
            "POST",
            "/v1/library/scan",
            headers=hdr,
            body={"path": str(intake), "depth": "deep"},
        )
        assert st == 202, started
        scan_id = started["scan_id"]

        # 1. Scanning an unallowed folder is refused with 403 path_not_allowed.
        st, err = _http_request(
            base_url,
            "POST",
            "/v1/library/scan",
            headers=hdr,
            body={"path": str(outside)},
        )
        assert (st, err["error"]["code"]) == (403, "path_not_allowed")

        # 2. Quick scan returns 200 with scan_id and proposals, without leaking fingerprints.
        st, quick = _http_request(
            base_url,
            "POST",
            "/v1/library/scan",
            headers=hdr,
            body={"path": str(intake)},
        )
        assert st == 200, quick
        validate(quick, "LibraryQuickScan")
        assert "fingerprints" not in quick
        [proposal] = quick["entries"]
        assert proposal["files"][0]["name"] == "alice.vcf"

        # 4. Library suggest cancel route succeeds cleanly on native wgsextractd.
        st, cancelled = _http_request(
            base_url,
            "DELETE",
            "/v1/library/suggest?id=11111111-1111-4111-8111-111111111111",
            headers=hdr,
        )
        assert st == 200 and cancelled == {"ok": True}

        # 3. Poll deep scan to done and import into mygenomes_library.
        st, lib_before = _http_request(base_url, "GET", "/v1/library", headers=hdr)
        assert st == 200
        deadline = time.monotonic() + 15.0
        deep_view: dict[str, Any] = {}
        while time.monotonic() < deadline:
            st, deep_view = _http_request(
                base_url, "GET", f"/v1/library/scan/{scan_id}", headers=hdr
            )
            assert st == 200, deep_view
            if deep_view["state"] != "running":
                break
            time.sleep(0.01)
        assert deep_view["state"] == "done", deep_view
        validate(deep_view, "LibraryDeepScan")
        [deep_prop] = deep_view["plan"]["entries"]

        st, imported = _http_request(
            base_url,
            "POST",
            "/v1/library/import",
            headers=hdr,
            body={
                "version": lib_before["version"],
                "scan_id": scan_id,
                "decisions": [
                    {
                        "key": deep_prop["key"],
                        "name": "Alice",
                        "lab": [f["id"] for f in deep_prop["files"]],
                    }
                ],
            },
        )
        assert st == 200, imported
        validate(imported, "LibraryImportResult")
        assert imported["imported"]
        assert any(mygenomes.rglob("genome-config.toml"))

        assert _stop_serve_gracefully(proc) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_serve_engine_go_library_removable_outputs_preview_preserves_files(
    tmp_path: Path, wgsextractd_binary: Path, record_property
) -> None:
    mygenomes = tmp_path / "mygenomes"
    person = mygenomes / "Alice"
    generated = person / "wgse" / "called.vcf.gz"
    generated.parent.mkdir(parents=True)
    original = person / "original.vcf"
    index = generated.with_suffix(generated.suffix + ".tbi")
    vcf = (
        b"##fileformat=VCFv4.2\n##contig=<ID=1,length=1000>\n"
        b"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tALICE\n"
        b"1\t10\t.\tA\tG\t.\tPASS\t.\tGT\t0/1\n"
    )
    original.write_bytes(vcf)
    generated.write_bytes(bgzf_block(vcf) + bgzf_block(b""))
    # Preview discovers index ownership without parsing the index's contents.
    index.write_bytes(b"TBI\x01")
    catalog = person / "genome-config.toml"
    catalog.write_text(
        "[entry]\nname = 'Alice'\nkind = 'genome'\n"
        "[[files]]\npath = 'original.vcf'\nrole = 'vcf'\norigin = 'lab'\n"
        "[[files]]\npath = 'wgse/called.vcf.gz'\nrole = 'vcf'\n"
        "origin = 'generated'\n",
        encoding="utf-8",
    )
    config = tmp_path / "config.toml"
    config.write_text(
        state_directory_setting(tmp_path)
        + f"mygenomes_library = {json.dumps(str(mygenomes))}\n",
        encoding="utf-8",
    )

    fixture_root = mygenomes.resolve()
    volumes = [
        volume
        for volume in psutil.disk_partitions(all=True)
        if fixture_root.is_relative_to(Path(volume.mountpoint).resolve())
    ]
    assert volumes, f"No mounted filesystem found for {fixture_root}"
    volume = max(volumes, key=lambda entry: len(Path(entry.mountpoint).parts))
    assert volume.fstype
    record_property("fixture_filesystem", volume.fstype)
    record_property("fixture_mountpoint", volume.mountpoint)
    record_property("fixture_path", str(fixture_root))
    record_property("host_system", platform.system())
    record_property(
        "host_architecture",
        os.environ.get("PROCESSOR_ARCHITEW6432") or platform.machine(),
    )
    record_property(
        "process_architecture",
        os.environ.get("PROCESSOR_ARCHITECTURE") or platform.machine(),
    )
    record_property("python_pointer_bits", sys.maxsize.bit_length() + 1)

    files = (original, generated, index, catalog, config)
    before = {}
    for path in files:
        identity = regular_file_identity(path)
        assert identity is not None, f"No file identity for {path}"
        before[path] = (path.read_bytes(), identity)
    directories = (mygenomes, person, generated.parent)
    directory_ids = {
        path: (path.stat().st_dev, path.stat().st_ino) for path in directories
    }
    entries = set(mygenomes.rglob("*"))

    def assert_fixtures_unchanged() -> None:
        assert set(mygenomes.rglob("*")) == entries
        for path in files:
            assert (path.read_bytes(), regular_file_identity(path)) == before[path], (
                path
            )
        for path in directories:
            assert (path.stat().st_dev, path.stat().st_ino) == directory_ids[path], path

    proc = _spawn_serve(
        config,
        ["--allow", str(mygenomes), "--port", "0", "--ready-json"],
        tmp_path=tmp_path,
        binary=wgsextractd_binary,
    )
    try:
        info = _read_ready_json(proc)
        base_url = info["url"].removesuffix("/v1")
        headers = {"Authorization": f"Bearer {info['token']}"}
        status, library = _http_request(base_url, "GET", "/v1/library", headers=headers)
        assert status == 200, library
        [alice] = library["people"]
        assert alice["name"] == "Alice"
        assert {file["origin"] for file in alice["files"]} == {"lab", "generated"}
        route = f"/v1/library/people/{quote(alice['id'], safe='')}/removable-outputs"
        previews = []
        for _ in range(2):
            status, preview = _http_request(base_url, "GET", route, headers=headers)
            assert status == 200, preview
            validate(preview, "LibraryRemovableOutputs")
            assert preview["version"]
            assert preview["destructive_allowed"] is False
            [output] = preview["files"]
            assert Path(output["path"]).resolve() == generated.resolve()
            assert [Path(path).resolve() for path in output["indexes"]] == [
                index.resolve()
            ]
            previews.append(preview)
            assert_fixtures_unchanged()
        assert previews[0] == previews[1]
        assert _stop_serve_gracefully(proc) == 0
        assert_fixtures_unchanged()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_windows_sigbreak_handler_catches_and_restores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_sigbreak = 21
    installed: list[tuple[int, Any]] = []
    previous_handler = object()

    def fake_signal(sig: int, handler: Any) -> Any:
        installed.append((sig, handler))
        return previous_handler if len(installed) == 1 else installed[-2][1]

    monkeypatch.setattr(signal, "SIGBREAK", fake_sigbreak, raising=False)
    monkeypatch.setattr(signal, "signal", fake_signal)

    with serve_cmd._windows_sigbreak_handler() as break_requested:
        assert break_requested() is False
        assert len(installed) == 1
        assert installed[0][0] == fake_sigbreak
        installed[0][1](fake_sigbreak, None)
        assert break_requested() is True

    assert installed[-1] == (fake_sigbreak, previous_handler)


def test_terminate_process_waits_for_stdin_eof_before_terminate() -> None:
    events: list[str] = []

    class _FakeStdin:
        def close(self) -> None:
            events.append("stdin.close")

    class _FakeProc:
        def __init__(self) -> None:
            self.stdin = _FakeStdin()
            self._exited = False

        def poll(self) -> int | None:
            return 0 if self._exited else None

        def wait(self, timeout: float | None = None) -> int:
            events.append(f"wait:{timeout}")
            self._exited = True
            return 0

        def terminate(self) -> None:
            events.append("terminate")

        def kill(self) -> None:
            events.append("kill")

    proc: Any = _FakeProc()
    serve_cmd._terminate_process(proc)
    assert events == ["stdin.close", "wait:3.0"]


@pytest.mark.parametrize("replacement", ["null", "[]"])
def test_remove_discovery_preserves_non_object_replacement(tmp_path, replacement):
    from wgsextract_cli.commands.serve import _remove_discovery

    path = tmp_path / "discovery.json"
    path.write_text(replacement)
    _remove_discovery(path)
    assert path.read_text() == replacement


@pytest.mark.parametrize("stalled", [False, True], ids=["early-exit", "timeout"])
def test_ready_failure_includes_child_diagnostics(tmp_path, monkeypatch, stalled):
    diagnostic = "serve startup diagnostic"
    script = (
        f"import sys, time; print({diagnostic!r}, file=sys.stderr, flush=True); "
        + ("time.sleep(60)" if stalled else "sys.exit(3)")
    )
    monkeypatch.setattr(
        "tests.test_serve_go_engine.get_cli_command",
        lambda: [sys.executable, "-c", script],
    )
    proc = _spawn_serve(tmp_path / "config.toml", [], tmp_path=tmp_path)
    try:
        with pytest.raises(AssertionError, match=diagnostic):
            _read_ready_json(proc, timeout=5)
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)
        proc.stdout.close()


def test_serve_spawns_keep_separate_diagnostic_logs(tmp_path, monkeypatch):
    for diagnostic in ("first diagnostic", "second diagnostic"):
        script = f"import sys; print({diagnostic!r}, file=sys.stderr, flush=True)"
        monkeypatch.setattr(
            "tests.test_serve_go_engine.get_cli_command",
            lambda script=script: [sys.executable, "-c", script],
        )
        with _spawn_serve(tmp_path / "config.toml", [], tmp_path=tmp_path) as proc:
            assert proc.wait(timeout=5) == 0
    assert sorted(
        path.read_text().strip() for path in tmp_path.glob("serve-stderr*.log")
    ) == ["first diagnostic", "second diagnostic"]

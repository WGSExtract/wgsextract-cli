"""Unit and integration tests for ``wgsextract serve --engine go``."""

from __future__ import annotations

import argparse
import http.client
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from tests.home_isolation import isolated_home_env, state_directory_setting
from tests.smoke_utils import get_cli_command
from wgsextract_cli.cli import parser
from wgsextract_cli.commands import serve as serve_cmd
from wgsextract_cli.core.utils import UsageError

ROOT = Path(__file__).resolve().parents[1]
DAEMON_DIR = ROOT / "daemon"
# Capture host Go cache locations before pytest's session home isolation runs so
# ``go build`` stays offline and reuses the warm build/module cache (<1s).
_GO_ENV_KEYS = (
    "HOME",
    "USERPROFILE",
    "XDG_CACHE_HOME",
    "GOPATH",
    "GOMODCACHE",
    "GOCACHE",
)
_HOST_GO_ENV: dict[str, str | None] = {key: os.environ.get(key) for key in _GO_ENV_KEYS}


def _parse_serve(argv: list[str]) -> argparse.Namespace:
    args, _ = parser.parse_args(*parser.build_parser(lazy=True), ["serve", *argv])
    return args


def _make_executable(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"#!/bin/sh\nexit 0\n")
    if sys.platform != "win32":
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _http_request(
    base_url: str,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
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
        data = json.loads(payload.decode("utf-8")) if payload else {}
        return resp.status, data
    finally:
        conn.close()


@pytest.fixture(scope="module")
def wgsextractd_binary(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Build a fresh wgsextractd binary in a temp dir once per module when Go is available."""
    go_bin = shutil.which("go")
    if go_bin and (DAEMON_DIR / "go.mod").is_file():
        binary_name = "wgsextractd.exe" if sys.platform == "win32" else "wgsextractd"
        dest = tmp_path_factory.mktemp("wgsextractd-bin") / binary_name
        build_env = {**os.environ, "CGO_ENABLED": "0", "GOPROXY": "off"}
        for key, value in _HOST_GO_ENV.items():
            if value is None:
                build_env.pop(key, None)
            else:
                build_env[key] = value
        result = subprocess.run(
            [go_bin, "build", "-o", str(dest), "./cmd/wgsextractd"],
            cwd=DAEMON_DIR,
            env=build_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        if result.returncode == 0 and dest.is_file():
            return dest
        existing = serve_cmd.find_wgsextractd()
        if existing is not None:
            return existing
        pytest.skip(
            f"offline go build unavailable ({result.stderr.strip() or result.returncode})"
        )
    existing = serve_cmd.find_wgsextractd()
    if existing is not None:
        return existing
    pytest.skip("go toolchain and wgsextractd binary are unavailable")


def test_serve_engine_flag_defaults_to_python_and_accepts_go() -> None:
    default_args = _parse_serve([])
    assert default_args.engine == "python"

    go_args = _parse_serve(["--engine", "go"])
    assert go_args.engine == "go"

    with pytest.raises(SystemExit) as exc:
        _parse_serve(["--engine", "invalid"])
    assert exc.value.code == 2


def test_find_wgsextractd_prefers_path_and_checks_python_siblings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    on_path = _make_executable(tmp_path / "pathbin" / "wgsextractd")
    monkeypatch.setattr(shutil, "which", lambda name: str(on_path))
    assert serve_cmd.find_wgsextractd() == on_path

    monkeypatch.setattr(shutil, "which", lambda name: None)
    fake_python = tmp_path / "venv" / "bin" / "python"
    fake_python.parent.mkdir(parents=True)
    fake_python.write_text("", encoding="utf-8")
    assert serve_cmd.find_wgsextractd(fake_python) is None

    binary_name = "wgsextractd.exe" if sys.platform == "win32" else "wgsextractd"
    sibling = _make_executable(tmp_path / "venv" / "scripts" / binary_name)
    assert serve_cmd.find_wgsextractd(fake_python) == sibling

    bin_sibling = _make_executable(tmp_path / "venv" / "bin" / binary_name)
    assert serve_cmd.find_wgsextractd(fake_python) == bin_sibling


def test_build_go_daemon_command_forwards_flags_and_deduplicates_roots(
    tmp_path: Path,
) -> None:
    binary = tmp_path / "wgsextractd"
    jobs_dir = tmp_path / "state" / "jobs"
    registry = tmp_path / "state" / "library.json"
    config_path = tmp_path / "config.toml"
    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    mygenomes = tmp_path / "mygenomes"
    workspace = tmp_path / "workspace"
    mcp_disc = tmp_path / "state" / "mcp.json"

    cmd = serve_cmd.build_go_daemon_command(
        binary,
        host="127.0.0.1",
        port=8765,
        jobs_dir=jobs_dir,
        library_registry=registry,
        config_path=config_path,
        allowed_roots=[root_a, root_b, root_a],
        python_executable="/opt/venv/bin/python",
        mygenomes_root=mygenomes,
        workspace_dir=workspace,
        allow_destructive=True,
        viewer_files=True,
        mcp=True,
        mcp_allow_jobs=True,
        mcp_discovery_file=mcp_disc,
    )

    assert cmd[0] == str(binary)
    assert "--native-jobs" in cmd
    assert "--native-library" in cmd
    assert "--allow-destructive" in cmd
    assert "--viewer-files" in cmd
    assert "--mcp" in cmd
    assert "--mcp-allow-jobs" in cmd
    pairs = list(zip(cmd, cmd[1:], strict=False))
    assert ("--host", "127.0.0.1") in pairs
    assert ("--port", "8765") in pairs
    assert ("--jobs-dir", str(jobs_dir)) in pairs
    assert ("--library-registry", str(registry)) in pairs
    assert ("--python", "/opt/venv/bin/python") in pairs
    assert ("--config-file", str(config_path)) in pairs
    assert ("--workspace-dir", str(workspace)) in pairs
    assert ("--mygenomes-dir", str(mygenomes)) in pairs
    assert ("--mcp-discovery-file", str(mcp_disc)) in pairs
    allow_values = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "--allow"]
    assert allow_values == [str(root_a), str(root_b)]


def test_serve_engine_go_missing_binary_raises_usage_error_with_build_hint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setattr(serve_cmd, "find_wgsextractd", lambda *a, **kw: None)
    args = _parse_serve(["--engine", "go", "--allow", str(work), "--ready-json"])

    with pytest.raises(UsageError) as exc:
        serve_cmd.run(args)

    assert "scripts/build_daemon_wheels.py" in str(exc.value)
    ready_error = json.loads(capsys.readouterr().out)
    assert "scripts/build_daemon_wheels.py" in ready_error["error"]["message"]


def test_serve_engine_go_rejects_mcp_stdio_clearly(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    args = _parse_serve(["--engine", "go", "--mcp", "--allow", str(work)])

    with pytest.raises(UsageError) as exc:
        serve_cmd.run(args)

    assert "--mcp-transport http" in str(exc.value)


def test_serve_engine_go_http_ready_json_routes_and_clean_shutdown(
    tmp_path: Path, wgsextractd_binary: Path
) -> None:
    work = tmp_path / "allowed"
    work.mkdir()
    state_dir = tmp_path / "state"
    config = tmp_path / "config.toml"
    config.write_text(state_directory_setting(tmp_path), encoding="utf-8")

    env = {
        **os.environ,
        **isolated_home_env(tmp_path / "home"),
        "PATH": f"{wgsextractd_binary.parent}{os.pathsep}{os.environ.get('PATH', '')}",
    }
    proc = subprocess.Popen(
        [
            *get_cli_command(),
            "--config",
            str(config),
            "serve",
            "--engine",
            "go",
            "--allow",
            str(work),
            "--port",
            "0",
            "--ready-json",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=env,
    )
    discovery = state_dir / "server" / "server.json"
    try:
        assert proc.stdout is not None
        ready_line = proc.stdout.readline()
        assert ready_line, (
            f"serve exited early: {proc.stderr.read() if proc.stderr else ''}"
        )
        info = json.loads(ready_line)
        assert info["url"].startswith("http://127.0.0.1:")
        assert info["url"].endswith("/v1")
        assert len(info["token"]) >= 32
        assert discovery.is_file()
        assert json.loads(discovery.read_text(encoding="utf-8")) == info
        if sys.platform != "win32":
            assert discovery.stat().st_mode & 0o777 == 0o600

        base_url = info["url"].removesuffix("/v1")
        status, health = _http_request(base_url, "GET", "/healthz")
        assert (status, health.get("ok")) == (200, True)

        unauth_status, _ = _http_request(base_url, "GET", "/v1/jobs")
        assert unauth_status == 401

        auth_headers = {"X-GFC-Token": info["token"]}
        jobs_status, jobs_doc = _http_request(
            base_url, "GET", "/v1/jobs", headers=auth_headers
        )
        assert jobs_status == 200 and "jobs" in jobs_doc

        lib_status, lib_doc = _http_request(
            base_url, "GET", "/v1/library", headers=auth_headers
        )
        assert lib_status == 200 and "people" in lib_doc

        if sys.platform == "win32":
            shut_status, _ = _http_request(
                base_url, "POST", "/api/shutdown", headers=auth_headers, body={}
            )
            assert shut_status == 200
        else:
            proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=10) == 0
        assert not discovery.exists()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_serve_engine_go_mcp_http_ready_json_and_shutdown(
    tmp_path: Path, wgsextractd_binary: Path
) -> None:
    work = tmp_path / "allowed"
    work.mkdir()
    state_dir = tmp_path / "state"
    config = tmp_path / "config.toml"
    config.write_text(state_directory_setting(tmp_path), encoding="utf-8")

    env = {
        **os.environ,
        **isolated_home_env(tmp_path / "home"),
        "PATH": f"{wgsextractd_binary.parent}{os.pathsep}{os.environ.get('PATH', '')}",
    }
    proc = subprocess.Popen(
        [
            *get_cli_command(),
            "--config",
            str(config),
            "serve",
            "--engine",
            "go",
            "--mcp-transport",
            "http",
            "--allow",
            str(work),
            "--port",
            "0",
            "--ready-json",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=env,
    )
    discovery = state_dir / "server" / "mcp.json"
    try:
        assert proc.stdout is not None
        ready_line = proc.stdout.readline()
        assert ready_line, (
            f"serve exited early: {proc.stderr.read() if proc.stderr else ''}"
        )
        info = json.loads(ready_line)
        assert info["url"].startswith("http://127.0.0.1:")
        assert info["url"].endswith("/mcp")
        assert len(info["token"]) >= 32
        assert discovery.is_file()
        assert json.loads(discovery.read_text(encoding="utf-8")) == info
        if sys.platform != "win32":
            assert discovery.stat().st_mode & 0o777 == 0o600

        base_url = info["url"].removesuffix("/mcp")
        status, reply = _http_request(
            base_url,
            "POST",
            "/mcp",
            headers={
                "Authorization": f"Bearer {info['token']}",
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
        assert status == 200
        assert reply.get("jsonrpc") == "2.0"
        assert "result" in reply

        if sys.platform == "win32":
            proc.terminate()
        else:
            proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=10) == 0
        assert not discovery.exists()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

"""Unit and integration tests for ``wgsextract serve`` backed by ``wgsextractd``."""

from __future__ import annotations

import argparse
import array
import contextlib
import http.client
import json
import os
import select
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import psutil
import pytest

from tests.cli_helpers import get_cli_command
from tests.home_isolation import isolated_home_env, state_directory_setting
from tests.server_preflight_helpers import ensure_wgsextractd_binary
from wgsextract_cli.cli import parser
from wgsextract_cli.commands import serve as serve_cmd
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.utils import UsageError

ROOT = Path(__file__).resolve().parents[1]
DAEMON_DIR = ROOT / "daemon"
_PREPARED_DAEMON_ENV = "WGSEXTRACTD_BIN"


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


_SERVE_ZYGOTE_CODE = textwrap.dedent(
    """
    import array, json, os, select, signal, socket, sys, traceback

    # Pre-import CLI serve and plan_helper modules once while single-threaded.
    import wgsextract_cli.main as cli_main
    from wgsextract_cli.commands import serve as serve_cmd
    from wgsextract_cli.server import plan_helper
    import wgsextract_cli.core.mygenomes.catalog
    import wgsextract_cli.core.mygenomes.library
    import wgsextract_cli.core.mygenomes.plan
    import wgsextract_cli.core.mygenomes.scan

    sock_path = sys.argv[1]
    shim_path = sys.argv[2]
    owner_pid = int(sys.argv[3])
    import time as _time
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(sock_path)
    server.listen(32)
    server.setblocking(False)
    sys.stdout.write("READY\\n")
    sys.stdout.flush()

    active = {}  # pid -> conn

    def _owner_alive():
        try:
            os.kill(owner_pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def _reap_finished():
        while active:
            try:
                pid, status = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                break
            if pid == 0:
                break
            conn = active.pop(pid, None)
            if conn is not None:
                rc = os.waitstatus_to_exitcode(status)
                try:
                    conn.sendall((json.dumps({"rc": rc}) + "\\n").encode("utf-8"))
                except OSError:
                    pass
                try:
                    conn.close()
                except OSError:
                    pass

    def _recv_request(conn):
        fds = array.array("i")
        chunks = []
        while True:
            msg, ancdata, _flags, _addr = conn.recvmsg(
                65536, socket.CMSG_SPACE(3 * fds.itemsize)
            )
            for cmsg_level, cmsg_type, cmsg_data in ancdata:
                if cmsg_level == socket.SOL_SOCKET and cmsg_type == socket.SCM_RIGHTS:
                    fds.frombytes(
                        cmsg_data[: len(cmsg_data) - (len(cmsg_data) % fds.itemsize)]
                    )
            if not msg:
                break
            chunks.append(msg)
            if b"\\n" in msg:
                break
        if not chunks:
            for fd in fds:
                os.close(fd)
            return None, []
        raw = b"".join(chunks).split(b"\\n", 1)[0]
        return json.loads(raw.decode("utf-8")), list(fds)

    try:
        last_owner_check = _time.monotonic()
        while True:
            _reap_finished()
            now = _time.monotonic()
            if now - last_owner_check >= 0.05:
                last_owner_check = now
                if not _owner_alive():
                    break
            watch = [server, *active.values()]
            readable, _, _ = select.select(watch, [], [], 0.005)
            for conn in list(active.values()):
                if conn in readable:
                    try:
                        peek = conn.recv(1, socket.MSG_PEEK)
                    except OSError:
                        peek = b""
                    if not peek:
                        for pid, c in list(active.items()):
                            if c is conn:
                                try:
                                    os.kill(pid, signal.SIGKILL)
                                except OSError:
                                    pass
                                try:
                                    conn.close()
                                except OSError:
                                    pass
                                active.pop(pid, None)
                                try:
                                    os.waitpid(pid, 0)
                                except ChildProcessError:
                                    pass
            if server in readable:
                conn, _ = server.accept()
                conn.setblocking(True)
                req, fds = _recv_request(conn)
                if req is None or req.get("shutdown"):
                    for fd in fds:
                        os.close(fd)
                    conn.close()
                    if req and req.get("shutdown"):
                        break
                    continue
                pid = os.fork()
                if pid == 0:
                    try:
                        server.close()
                        conn.close()
                        for other in active.values():
                            other.close()
                        if len(fds) == 3:
                            in_fd, out_fd, err_fd = fds
                        else:
                            in_fd = os.open(os.devnull, os.O_RDONLY)
                            out_fd, err_fd = fds[0], fds[1]
                        os.dup2(in_fd, 0)
                        os.dup2(out_fd, 1)
                        os.dup2(err_fd, 2)
                        os.close(in_fd)
                        os.close(out_fd)
                        os.close(err_fd)
                        os.chdir(req["cwd"])
                        os.environ.clear()
                        os.environ.update(req["env"])
                        mode = req["mode"]
                        rc = 0
                        try:
                            if mode == "serve":
                                orig_build = serve_cmd.build_go_daemon_command

                                def _build_with_shim(*args, **kwargs):
                                    if kwargs.get("python_executable") == sys.executable:
                                        kwargs["python_executable"] = shim_path
                                    return orig_build(*args, **kwargs)

                                serve_cmd.build_go_daemon_command = _build_with_shim
                                sys.argv[:] = ["wgsextract", *req["argv"]]
                                cli_main.main(req["argv"])
                            elif mode == "plan_helper":
                                sys.argv[:] = [plan_helper.__file__, *req["argv"]]
                                rc = int(plan_helper.main() or 0)
                            else:
                                raise RuntimeError(f"Unknown mode: {mode}")
                        except SystemExit as exc:
                            if isinstance(exc.code, int):
                                rc = exc.code
                            elif exc.code is None:
                                rc = 0
                            else:
                                sys.stderr.write(f"{exc.code}\\n")
                                rc = 1
                        except BaseException:
                            traceback.print_exc()
                            rc = 1
                        try:
                            sys.stdout.flush()
                        except Exception:
                            pass
                        try:
                            sys.stderr.flush()
                        except Exception:
                            pass
                        os._exit(rc)
                    except BaseException:
                        os._exit(1)
                for fd in fds:
                    os.close(fd)
                conn.sendall((json.dumps({"pid": pid}) + "\\n").encode("utf-8"))
                active[pid] = conn
    finally:
        for pid, conn in list(active.items()):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass
            try:
                os.waitpid(pid, 0)
            except ChildProcessError:
                pass
        server.close()
        for p in (sock_path, shim_path):
            try:
                os.unlink(p)
            except OSError:
                pass
        try:
            os.rmdir(os.path.dirname(sock_path))
        except OSError:
            pass
    """
)


def _plan_helper_shim_script(real_python: str, sock_path: str) -> str:
    return (
        f"#!{real_python} -S\n"
        "import array, json, os, signal, socket, sys\n"
        f"REAL_PY = {real_python!r}\n"
        f"SOCK = {sock_path!r}\n"
        "args = sys.argv[1:]\n"
        "if len(args) < 2 or args[0] != '-m' or args[1] != 'wgsextract_cli.server.plan_helper':\n"
        "    os.execv(REAL_PY, [REAL_PY, *args])\n"
        "conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
        "conn.connect(SOCK)\n"
        "payload = (json.dumps({'mode': 'plan_helper', 'argv': args[2:], 'env': dict(os.environ), 'cwd': os.getcwd()}) + '\\n').encode('utf-8')\n"
        "conn.sendmsg([payload], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array('i', [0, 1, 2]))])\n"
        "devnull = os.open(os.devnull, os.O_RDWR)\n"
        "os.dup2(devnull, 0)\n"
        "os.dup2(devnull, 1)\n"
        "os.dup2(devnull, 2)\n"
        "os.close(devnull)\n"
        "buf = b''\n"
        "while b'\\n' not in buf:\n"
        "    chunk = conn.recv(4096)\n"
        "    if not chunk:\n"
        "        os._exit(1)\n"
        "    buf += chunk\n"
        "first, buf = buf.split(b'\\n', 1)\n"
        "child_pid = int(json.loads(first.decode('utf-8'))['pid'])\n"
        "def _fwd(signum, _frame):\n"
        "    try:\n"
        "        os.kill(child_pid, signum)\n"
        "    except OSError:\n"
        "        pass\n"
        "signal.signal(signal.SIGTERM, _fwd)\n"
        "signal.signal(signal.SIGINT, _fwd)\n"
        "while b'\\n' not in buf:\n"
        "    try:\n"
        "        chunk = conn.recv(4096)\n"
        "    except InterruptedError:\n"
        "        continue\n"
        "    if not chunk:\n"
        "        os._exit(1)\n"
        "    buf += chunk\n"
        "rc = int(json.loads(buf.split(b'\\n', 1)[0].decode('utf-8'))['rc'])\n"
        "conn.close()\n"
        "os._exit(rc)\n"
    )


class _ForkedServeProc:
    """``subprocess.Popen``-compatible handle for a zygote-forked ``wgsextract serve``."""

    def __init__(
        self,
        conn: socket.socket,
        pid: int,
        stdout: Any,
        stderr: Any,
        initial_buf: bytes = b"",
    ) -> None:
        self._conn = conn
        self._buf = initial_buf
        self.pid = pid
        self.stdout = stdout
        self.stderr = stderr
        self.returncode: int | None = None

    def _read_rc(self, timeout: float | None) -> int | None:
        if self.returncode is not None:
            return self.returncode
        deadline = None if timeout is None else time.monotonic() + timeout
        while b"\n" not in self._buf:
            remaining = (
                None if deadline is None else max(0.0, deadline - time.monotonic())
            )
            ready, _, _ = select.select([self._conn], [], [], remaining)
            if not ready:
                return None
            chunk = self._conn.recv(4096)
            if not chunk:
                self.returncode = -1
                return self.returncode
            self._buf += chunk
        self.returncode = int(
            json.loads(self._buf.split(b"\n", 1)[0].decode("utf-8"))["rc"]
        )
        return self.returncode

    def poll(self) -> int | None:
        return self.returncode if self.returncode is not None else self._read_rc(0.0)

    def wait(self, timeout: float | None = None) -> int:
        rc = self._read_rc(timeout)
        if rc is None:
            raise subprocess.TimeoutExpired(cmd="serve-zygote", timeout=timeout or 0.0)
        self.close()
        return rc

    def send_signal(self, sig: int) -> None:
        if self.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(self.pid, sig)

    def terminate(self) -> None:
        self.send_signal(signal.SIGTERM)

    def kill(self) -> None:
        self.send_signal(signal.SIGKILL)

    def close(self) -> None:
        for stream in (self.stdout, self.stderr):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()
        with contextlib.suppress(OSError):
            self._conn.close()


class _PosixServeZygote:
    def __init__(
        self, sock_path: str, proc: subprocess.Popen[str] | None, owned: bool
    ) -> None:
        self._sock_path = sock_path
        self._proc = proc
        self._owned = owned

    @classmethod
    def connect_or_start(cls, shared_dir: Path) -> _PosixServeZygote:
        shared_dir.mkdir(parents=True, exist_ok=True)
        meta_path = shared_dir / "meta.json"
        is_xdist = bool(os.environ.get("PYTEST_XDIST_WORKER"))
        owner_pid = os.getppid() if is_xdist else os.getpid()

        def _try_existing() -> _PosixServeZygote | None:
            if not meta_path.is_file():
                return None
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                sock_path = str(meta["sock"])
                pid = int(meta["pid"])
                os.kill(pid, 0)
                if Path(sock_path).exists():
                    return cls(sock_path, None, owned=False)
            except (OSError, ValueError, KeyError):
                return None
            return None

        if existing := _try_existing():
            return existing
        with build_lock(str(shared_dir / ".zygote.lock")):
            if existing := _try_existing():
                return existing
            sock_dir = Path(tempfile.mkdtemp(prefix="wgss_"))
            sock_path = str(sock_dir / "s.sock")
            shim_path = sock_dir / "pyshim"
            shim_path.write_bytes(
                _plan_helper_shim_script(sys.executable, sock_path).encode("utf-8")
            )
            shim_path.chmod(shim_path.stat().st_mode | stat.S_IXUSR)
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    _SERVE_ZYGOTE_CODE,
                    sock_path,
                    str(shim_path),
                    str(owner_pid),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                start_new_session=is_xdist,
            )
            assert proc.stdout is not None
            ready = proc.stdout.readline()
            proc.stdout.close()
            if ready.strip() != "READY":
                stderr = proc.stderr.read() if proc.stderr else ""
                if proc.stderr is not None:
                    proc.stderr.close()
                proc.kill()
                shutil.rmtree(sock_dir, ignore_errors=True)
                raise RuntimeError(f"Serve zygote failed to start: {stderr}")
            if proc.stderr is not None:
                proc.stderr.close()
            staged = shared_dir / f".meta.{os.getpid()}.tmp"
            staged.write_text(
                json.dumps({"sock": sock_path, "pid": proc.pid}), encoding="utf-8"
            )
            staged.replace(meta_path)
            return cls(sock_path, None if is_xdist else proc, owned=not is_xdist)

    def spawn_serve(self, argv: list[str], env: dict[str, str]) -> _ForkedServeProc:
        out_r, out_w = os.pipe()
        err_r, err_w = os.pipe()
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            conn.connect(self._sock_path)
            payload = (
                json.dumps(
                    {
                        "mode": "serve",
                        "argv": argv,
                        "env": env,
                        "cwd": os.getcwd(),
                    }
                )
                + "\n"
            ).encode("utf-8")
            conn.sendmsg(
                [payload],
                [
                    (
                        socket.SOL_SOCKET,
                        socket.SCM_RIGHTS,
                        array.array("i", [out_w, err_w]),
                    )
                ],
            )
            os.close(out_w)
            os.close(err_w)
            buf = b""
            while b"\n" not in buf:
                chunk = conn.recv(4096)
                if not chunk:
                    raise RuntimeError("Serve zygote closed before returning child PID")
                buf += chunk
            first, rest = buf.split(b"\n", 1)
            pid = int(json.loads(first.decode("utf-8"))["pid"])
            return _ForkedServeProc(
                conn,
                pid,
                os.fdopen(out_r, "r", encoding="utf-8"),
                os.fdopen(err_r, "r", encoding="utf-8"),
                rest,
            )
        except BaseException:
            conn.close()
            for fd in (out_r, err_r, out_w, err_w):
                with contextlib.suppress(OSError):
                    os.close(fd)
            raise

    def close(self) -> None:
        if not self._owned:
            return
        with contextlib.suppress(OSError):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.connect(self._sock_path)
                conn.sendall(b'{"shutdown": true}\n')
        if self._proc is not None:
            with contextlib.suppress(subprocess.TimeoutExpired):
                self._proc.wait(timeout=3)
            if self._proc.poll() is None:
                self._proc.kill()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    self._proc.wait(timeout=2)
        shutil.rmtree(Path(self._sock_path).parent, ignore_errors=True)


_ACTIVE_SERVE_ZYGOTE: _PosixServeZygote | None = None
_SERVE_ZYGOTE_DIR: Path | None = None


def _get_serve_zygote() -> _PosixServeZygote | None:
    global _ACTIVE_SERVE_ZYGOTE
    if (
        sys.platform == "win32"
        or not hasattr(socket, "AF_UNIX")
        or not hasattr(os, "fork")
        or _SERVE_ZYGOTE_DIR is None
    ):
        return None
    if _ACTIVE_SERVE_ZYGOTE is None:
        _ACTIVE_SERVE_ZYGOTE = _PosixServeZygote.connect_or_start(_SERVE_ZYGOTE_DIR)
    return _ACTIVE_SERVE_ZYGOTE


@pytest.fixture(scope="module", autouse=True)
def _serve_zygote_cleanup(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    global _ACTIVE_SERVE_ZYGOTE, _SERVE_ZYGOTE_DIR
    _SERVE_ZYGOTE_DIR = tmp_path_factory.getbasetemp().parent / "r67_serve_zygote"
    yield
    if _ACTIVE_SERVE_ZYGOTE is not None:
        zygote = _ACTIVE_SERVE_ZYGOTE
        _ACTIVE_SERVE_ZYGOTE = None
        zygote.close()
    _SERVE_ZYGOTE_DIR = None


def _spawn_serve(
    config: Path,
    serve_args: list[str],
    *,
    tmp_path: Path,
    binary: Path | None = None,
) -> Any:
    env = {
        **os.environ,
        **isolated_home_env(tmp_path / "home"),
    }
    if binary is not None:
        env["PATH"] = f"{binary.parent}{os.pathsep}{os.environ.get('PATH', '')}"
    cli_args = [
        "--config",
        str(config),
        "serve",
        *serve_args,
    ]
    zygote = _get_serve_zygote()
    if zygote is not None:
        return zygote.spawn_serve(cli_args, env)
    creationflags = (
        getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        if sys.platform == "win32"
        else 0
    )
    return subprocess.Popen(
        [*get_cli_command(), *cli_args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=env,
        creationflags=creationflags,
    )


def _stop_serve_gracefully(proc: Any) -> int:
    if sys.platform == "win32":
        proc.send_signal(signal.CTRL_BREAK_EVENT)
    else:
        proc.send_signal(signal.SIGTERM)
    return proc.wait(timeout=15)


def _read_ready_json(proc: Any) -> dict[str, Any]:
    assert proc.stdout is not None
    ready_line = proc.stdout.readline()
    assert ready_line, (
        f"serve exited early (rc={proc.poll()}): "
        f"{proc.stderr.read() if proc.stderr else ''}"
    )
    data = json.loads(ready_line)
    assert isinstance(data, dict)
    return data


@pytest.fixture(scope="module")
def wgsextractd_binary(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Use a prepared ``WGSEXTRACTD_BIN`` or share one compiled ``wgsextractd`` across workers."""
    prepared = os.environ.get(_PREPARED_DAEMON_ENV)
    if prepared:
        candidate = Path(prepared)
        if not candidate.is_file():
            pytest.fail(f"{_PREPARED_DAEMON_ENV}={prepared!r} is not a file")
        return candidate

    shared_dir = tmp_path_factory.getbasetemp().parent / "shared_wgsextractd_bin"
    shared_dir.mkdir(parents=True, exist_ok=True)
    binary_name = "wgsextractd.exe" if sys.platform == "win32" else "wgsextractd"
    cached_bin = shared_dir / binary_name
    ready_marker = shared_dir / ".ready"
    if not ready_marker.is_file() or not cached_bin.is_file():
        with build_lock(str(shared_dir / ".build.lock")):
            if not ready_marker.is_file() or not cached_bin.is_file():
                built = ensure_wgsextractd_binary()
                staged = shared_dir / f".{binary_name}.{os.getpid()}.tmp"
                shutil.copy2(built, staged)
                staged.replace(cached_bin)
                ready_marker.write_bytes(b"ok\n")
    return cached_bin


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
    work = tmp_path / "allowed"
    work.mkdir()
    jobs_dir = tmp_path / "state" / "server" / "jobs"
    jobs_dir.mkdir(parents=True)
    record_file = jobs_dir / "old-job-0001.json"
    record_file.write_text(
        json.dumps(
            {
                "schema": "wgsextract.job/1",
                "id": "old-job-0001",
                "op": "info",
                "kind": "job",
                "status": "succeeded",
                "created": "2025-01-01T00:00:00Z",
                "finished": "2025-01-01T00:01:00Z",
                "params": {},
            }
        ),
        encoding="utf-8",
    )

    config = tmp_path / "config.toml"
    config.write_text(state_directory_setting(tmp_path), encoding="utf-8")

    # High --job-history-min-jobs protects history even with max-bytes=1.
    proc_keep = _spawn_serve(
        config,
        [
            "--allow",
            str(work),
            "--job-history-min-jobs",
            "5",
            "--job-history-max-bytes",
            "1",
            "--port",
            "0",
            "--ready-json",
        ],
        tmp_path=tmp_path,
        binary=wgsextractd_binary,
    )
    try:
        info = _read_ready_json(proc_keep)
        base_url = info["url"].removesuffix("/v1")
        st, hist = _http_request(
            base_url,
            "GET",
            "/v1/job-history",
            headers={"Authorization": f"Bearer {info['token']}"},
        )
        assert st == 200 and hist["jobs"] == 1
        assert record_file.is_file()
        assert _stop_serve_gracefully(proc_keep) == 0
    finally:
        if proc_keep.poll() is None:
            proc_keep.kill()
            proc_keep.wait(timeout=5)

    # Explicit --job-history-min-jobs 0 --job-history-max-bytes 0 prunes old prunable jobs.
    proc_prune = _spawn_serve(
        config,
        [
            "--allow",
            str(work),
            "--job-history-min-jobs",
            "0",
            "--job-history-max-bytes",
            "0",
            "--port",
            "0",
            "--ready-json",
        ],
        tmp_path=tmp_path,
        binary=wgsextractd_binary,
    )
    try:
        info = _read_ready_json(proc_prune)
        base_url = info["url"].removesuffix("/v1")
        st, hist = _http_request(
            base_url,
            "GET",
            "/v1/job-history",
            headers={"Authorization": f"Bearer {info['token']}"},
        )
        assert st == 200 and hist["jobs"] == 0
        assert not record_file.exists()
        assert _stop_serve_gracefully(proc_prune) == 0
    finally:
        if proc_prune.poll() is None:
            proc_prune.kill()
            proc_prune.wait(timeout=5)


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
            "op": "info",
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
        mcp2 = _spawn_serve(
            config,
            [
                "--mcp-transport",
                "http",
                "--allow",
                str(work),
                "--port",
                "0",
                "--ready-json",
            ],
            tmp_path=tmp_path,
            binary=wgsextractd_binary,
        )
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
        assert "scan_id" in quick and "fingerprints" not in quick
        [proposal] = quick["entries"]
        assert proposal["files"][0]["name"] == "alice.vcf"

        # 3. Deep scan returns 202, polls to done, and imports into mygenomes_library.
        st, started = _http_request(
            base_url,
            "POST",
            "/v1/library/scan",
            headers=hdr,
            body={"path": str(intake), "depth": "deep"},
        )
        assert st == 202, started
        scan_id = started["scan_id"]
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
        [deep_prop] = deep_view["plan"]["entries"]

        st, lib_before = _http_request(base_url, "GET", "/v1/library", headers=hdr)
        assert st == 200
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
        assert imported["imported"]
        assert any(mygenomes.rglob("genome-config.toml"))

        # 4. Library suggest cancel route succeeds cleanly on native wgsextractd.
        st, cancelled = _http_request(
            base_url,
            "DELETE",
            "/v1/library/suggest?id=11111111-1111-4111-8111-111111111111",
            headers=hdr,
        )
        assert st == 200 and cancelled == {"ok": True}

        assert _stop_serve_gracefully(proc) == 0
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

"""Warm POSIX worker zygote for server integration test suites (#2297).

Forks genuine isolated OS child processes (real PIDs, process groups, signals,
stdin/stdout/stderr pipes, environment, and working directory) from a clean
single-threaded Python zygote that has already imported the server worker and
CLI entrypoints. Falls back transparently to real ``spawn_worker`` /
``subprocess.Popen`` on platforms without ``fork`` and ``SCM_RIGHTS``.
"""

from __future__ import annotations

import array
import atexit
import contextlib
import io
import json
import os
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import types
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, cast

import pytest

from wgsextract_cli.core import workspace_activity
from wgsextract_cli.server import jobs as server_jobs
from wgsextract_cli.server.worker_process import spawn_worker as _real_spawn_worker

_REAL_POPEN = subprocess.Popen
_REAL_PYTHON = os.path.normcase(os.path.abspath(sys.executable))

_POSIX_ZYGOTE_SUPPORTED = (
    sys.platform != "win32"
    and hasattr(os, "fork")
    and hasattr(socket, "AF_UNIX")
    and hasattr(socket, "SCM_RIGHTS")
)

_ZYGOTE_DAEMON = r"""
import array
import contextlib
import importlib
import json
import logging
import os
import select
import signal
import socket
import struct
import sys
import traceback

sock_path = sys.argv[1]
parent_fd = int(sys.argv[2])

# Pre-import heavy immutable modules while this process is single-threaded.
for _mod in (
    "wgsextract_cli.server.worker",
    "wgsextract_cli.server.http_api",
    "wgsextract_cli.server.mcp_http",
    "wgsextract_cli.server.jobs",
    "wgsextract_cli.server.operations",
    "wgsextract_cli.server.preflight",
    "wgsextract_cli.api",
    "wgsextract_cli.api._public",
    "wgsextract_cli.api._runtime",
    "wgsextract_cli.api._server_bam",
    "wgsextract_cli.api.analyze",
    "wgsextract_cli.api.ancestry",
    "wgsextract_cli.api.bam",
    "wgsextract_cli.api.extract",
    "wgsextract_cli.api.health",
    "wgsextract_cli.api.info",
    "wgsextract_cli.api.lineage",
    "wgsextract_cli.api.microarray",
    "wgsextract_cli.api.reads",
    "wgsextract_cli.api.ref",
    "wgsextract_cli.api.vcf",
    "wgsextract_cli.commands.bam",
    "wgsextract_cli.commands.info",
    "wgsextract_cli.commands.reads",
    "wgsextract_cli.commands.vcf",
    "wgsextract_cli.commands.vcf.annotate",
    "wgsextract_cli.commands.vcf.sv_freq",
    "wgsextract_cli.commands._extract_yfull",
    "wgsextract_cli.main",
    "wgsextract_cli.cli.parser",
    "wgsextract_cli.core.config",
    "wgsextract_cli.core.dependencies",
    "tests.consent_worker",
    "tests.test_online_only_files",
):
    with contextlib.suppress(Exception):
        importlib.import_module(_mod)

from wgsextract_cli.core import config as _cfg
from wgsextract_cli.core import dependencies as _deps
from wgsextract_cli.main import main as _cli_main
from wgsextract_cli.server import operations as _server_ops
from wgsextract_cli.server import worker as _server_worker

with contextlib.suppress(Exception):
    _server_ops.all_operations()

_INITIAL_PATH = os.environ.get("PATH", "")

wake_r, wake_w = os.pipe()
os.set_blocking(wake_r, False)
os.set_blocking(wake_w, False)
signal.signal(signal.SIGCHLD, lambda _s, _f: None)
signal.set_wakeup_fd(wake_w, warn_on_full_buffer=False)

server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
server.bind(sock_path)
server.listen(64)

children: dict[int, int] = {}  # pid -> done_w fd


def _reap() -> None:
    while True:
        try:
            pid, status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            break
        if pid == 0:
            break
        done_w = children.pop(pid, None)
        if done_w is not None:
            with contextlib.suppress(OSError):
                os.write(done_w, struct.pack("i", status))
            with contextlib.suppress(OSError):
                os.close(done_w)


def _run_child(
    req: dict,
    in_fd: int,
    out_fd: int,
    err_fd: int,
    close_fds: list[int],
) -> None:
    for fd in close_fds:
        with contextlib.suppress(OSError):
            os.close(fd)
    signal.set_wakeup_fd(-1)
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    if req.get("start_new_session"):
        os.setsid()
    # Map passed fds onto 0, 1, 2 without clobbering each other.
    targets = [in_fd, out_fd, err_fd]
    staged = [os.dup(fd) for fd in targets]
    for fd in set(targets):
        if fd > 2:
            with contextlib.suppress(OSError):
                os.close(fd)
    for dst, src in enumerate(staged):
        os.dup2(src, dst)
        os.close(src)
    sys.stdin = open(0, "r", encoding="utf-8", errors="replace", closefd=False)
    sys.stdout = open(
        1, "w", buffering=1, encoding="utf-8", errors="replace", closefd=False
    )
    sys.stderr = open(
        2, "w", buffering=1, encoding="utf-8", errors="replace", closefd=False
    )
    env = req.get("env")
    if isinstance(env, dict):
        os.environ.clear()
        os.environ.update(env)
    cwd = req.get("cwd")
    if cwd:
        os.chdir(cwd)
    logging.root.handlers.clear()
    _cfg.set_config_path(None)
    _cfg.reload_settings()
    _deps.clear_tool_caches()

    mode = req["mode"]
    rc = 0
    try:
        if mode == "worker":
            sys.argv = list(req["argv"])
            rc = _server_worker.main()
        elif mode == "main":
            argv = list(req["argv"])
            sys.argv = argv
            _cli_main(argv[1:])
        elif mode == "exec":
            sys.argv = list(req["argv"])
            exec(compile(req["code"], "<string>", "exec"), {"__name__": "__main__"})
        else:
            rc = 2
    except SystemExit as exc:
        if exc.code is None:
            rc = 0
        elif isinstance(exc.code, int):
            rc = exc.code
        else:
            sys.stderr.write(f"{exc.code}\n")
            rc = 1
    except BaseException:
        traceback.print_exc()
        rc = 1
    finally:
        with contextlib.suppress(Exception):
            sys.stdout.flush()
        with contextlib.suppress(Exception):
            sys.stderr.flush()
    os._exit(rc)


try:
    while True:
        try:
            readable, _, _ = select.select([server, wake_r, parent_fd], [], [], 1.0)
        except InterruptedError:
            _reap()
            continue
        if wake_r in readable:
            with contextlib.suppress(OSError):
                os.read(wake_r, 4096)
            _reap()
        if parent_fd in readable:
            break
        if server in readable:
            conn, _ = server.accept()
            received_fds: list[int] = []
            try:
                msg, ancdata, _flags, _addr = conn.recvmsg(
                    262144, socket.CMSG_SPACE(3 * array.array("i").itemsize)
                )
                for cmsg_level, cmsg_type, cmsg_data in ancdata:
                    if (
                        cmsg_level == socket.SOL_SOCKET
                        and cmsg_type == socket.SCM_RIGHTS
                    ):
                        fds = array.array("i")
                        fds.frombytes(
                            cmsg_data[: len(cmsg_data) - (len(cmsg_data) % fds.itemsize)]
                        )
                        received_fds.extend(fds)
                req = json.loads(msg.decode("utf-8"))
                done_r, done_w = os.pipe()
                in_fd, out_fd, err_fd = received_fds[:3]
                pid = os.fork()
                if pid == 0:
                    extra_close = [
                        server.fileno(),
                        conn.fileno(),
                        wake_r,
                        wake_w,
                        parent_fd,
                        done_r,
                        done_w,
                        *children.values(),
                    ]
                    _run_child(req, in_fd, out_fd, err_fd, extra_close)
                children[pid] = done_w
                os.close(in_fd)
                os.close(out_fd)
                os.close(err_fd)
                payload = json.dumps({"pid": pid}).encode("utf-8")
                conn.sendmsg(
                    [payload],
                    [
                        (
                            socket.SOL_SOCKET,
                            socket.SCM_RIGHTS,
                            array.array("i", [done_r]),
                        )
                    ],
                )
                os.close(done_r)
            finally:
                conn.close()
        _reap()
finally:
    server.close()
    for pid in list(children):
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)
"""


class _ZygoteProcess:
    """Popen-compatible wrapper around a real OS child forked by the zygote."""

    def __init__(
        self,
        args: list[str],
        pid: int,
        done_r: int,
        stdin: Any,
        stdout: Any,
        stderr: Any,
    ) -> None:
        self.args = args
        self.pid = pid
        self._done_r: int | None = done_r
        self.stdin = stdin
        self.stdout = stdout
        self.stderr = stderr
        self.returncode: int | None = None
        self._lock = threading.Lock()

    def _consume_status(self, timeout: float | None) -> int | None:
        with self._lock:
            if self.returncode is not None:
                return self.returncode
            fd = self._done_r
            if fd is None:
                return self.returncode
            deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
            while True:
                remaining = (
                    None if deadline is None else max(0.0, deadline - time.monotonic())
                )
                try:
                    ready, _, _ = select.select([fd], [], [], remaining)
                except InterruptedError:
                    continue
                if not ready:
                    return None
                raw = b""
                while len(raw) < 4:
                    chunk = os.read(fd, 4 - len(raw))
                    if not chunk:
                        break
                    raw += chunk
                os.close(fd)
                self._done_r = None
                if len(raw) == 4:
                    (status,) = struct.unpack("i", raw)
                    self.returncode = os.waitstatus_to_exitcode(status)
                else:
                    self.returncode = -1
                return self.returncode

    def poll(self) -> int | None:
        return self._consume_status(0.0)

    def wait(self, timeout: float | None = None) -> int:
        code = self._consume_status(timeout)
        if code is None:
            raise subprocess.TimeoutExpired(self.args, timeout or 0.0)
        return code

    def send_signal(self, sig: int) -> None:
        if self.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(self.pid, sig)

    def terminate(self) -> None:
        self.send_signal(signal.SIGTERM)

    def kill(self) -> None:
        self.send_signal(signal.SIGKILL)

    def communicate(
        self, input: str | bytes | None = None, timeout: float | None = None
    ) -> tuple[Any, Any]:
        if self.stdin is not None:
            if input is not None:
                with contextlib.suppress(BrokenPipeError, OSError):
                    self.stdin.write(input)
                    self.stdin.flush()
            with contextlib.suppress(OSError):
                self.stdin.close()
        out_data: Any = None
        err_data: Any = None
        out_exc: list[BaseException] = []

        def _drain(stream: Any, target: list[Any]) -> None:
            try:
                target.append(stream.read())
            except BaseException as exc:
                out_exc.append(exc)
            finally:
                with contextlib.suppress(OSError):
                    stream.close()

        threads: list[threading.Thread] = []
        out_box: list[Any] = []
        err_box: list[Any] = []
        if self.stdout is not None:
            t = threading.Thread(
                target=_drain, args=(self.stdout, out_box), daemon=True
            )
            t.start()
            threads.append(t)
        if self.stderr is not None:
            t = threading.Thread(
                target=_drain, args=(self.stderr, err_box), daemon=True
            )
            t.start()
            threads.append(t)
        self.wait(timeout=timeout)
        for t in threads:
            t.join(timeout=5.0)
        if out_exc:
            raise out_exc[0]
        if out_box:
            out_data = out_box[0]
        if err_box:
            err_data = err_box[0]
        return out_data, err_data

    def __enter__(self) -> _ZygoteProcess:
        return self

    def __exit__(self, *_exc: object) -> None:
        for stream in (self.stdin, self.stdout, self.stderr):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()
        self.wait()

    def __del__(self) -> None:
        fd = getattr(self, "_done_r", None)
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
            self._done_r = None


class _ZygoteClient:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._dir: Path | None = None
        self._sock_path: Path | None = None
        self._proc: subprocess.Popen[bytes] | None = None
        self._keepalive_w: int | None = None

    def _ensure_started(self) -> Path:
        if (
            self._proc is not None
            and self._proc.poll() is None
            and self._sock_path is not None
        ):
            return self._sock_path
        self.close()
        root = Path(tempfile.mkdtemp(prefix="wgse-worker-zygote-"))
        sock_path = root / "zygote.sock"
        keep_r, keep_w = os.pipe()
        os.set_inheritable(keep_r, True)
        env = os.environ.copy()
        repo_root = str(Path(__file__).resolve().parents[1])
        src_root = str(Path(__file__).resolve().parents[1] / "src")
        existing = env.get("PYTHONPATH", "")
        parts = [p for p in (repo_root, src_root, existing) if p]
        env["PYTHONPATH"] = os.pathsep.join(parts)
        proc = _REAL_POPEN(
            [sys.executable, "-c", _ZYGOTE_DAEMON, str(sock_path), str(keep_r)],
            pass_fds=(keep_r,),
            env=env,
            stdin=subprocess.DEVNULL,
        )
        os.close(keep_r)
        deadline = time.monotonic() + 30.0
        while not sock_path.exists():
            if proc.poll() is not None:
                os.close(keep_w)
                shutil.rmtree(root, ignore_errors=True)
                raise RuntimeError(
                    f"Worker zygote failed to start (exit {proc.returncode})"
                )
            if time.monotonic() >= deadline:
                proc.kill()
                proc.wait()
                os.close(keep_w)
                shutil.rmtree(root, ignore_errors=True)
                raise RuntimeError("Worker zygote timed out starting")
            time.sleep(0.01)
        self._dir = root
        self._sock_path = sock_path
        self._proc = proc
        self._keepalive_w = keep_w
        return sock_path

    def spawn(
        self,
        args: list[str],
        *,
        mode: str,
        argv: list[str],
        code: str = "",
        kwargs: Mapping[str, Any],
        start_new_session: bool,
    ) -> _ZygoteProcess:
        stdin_spec = kwargs.get("stdin")
        stdout_spec = kwargs.get("stdout")
        stderr_spec = kwargs.get("stderr")
        text = bool(kwargs.get("text") or kwargs.get("universal_newlines"))
        encoding = kwargs.get("encoding") or ("utf-8" if text else None)
        errors = kwargs.get("errors") or ("replace" if text else None)
        bufsize = kwargs.get("bufsize", -1)
        if text and bufsize == 1:
            line_buffering = True
        else:
            line_buffering = False

        to_close_parent: list[int] = []

        def _open_stream(
            spec: Any, *, is_input: bool, fallback_fd: int
        ) -> tuple[int, Any]:
            if spec == subprocess.PIPE:
                r_fd, w_fd = os.pipe()
                if is_input:
                    to_close_parent.append(r_fd)
                    stream: Any = os.fdopen(
                        w_fd,
                        "w" if text else "wb",
                        buffering=1 if line_buffering else -1,
                        encoding=encoding if text else None,
                        errors=errors if text else None,
                    )
                    return r_fd, stream
                to_close_parent.append(w_fd)
                stream = os.fdopen(
                    r_fd,
                    "r" if text else "rb",
                    buffering=1 if line_buffering else -1,
                    encoding=encoding if text else None,
                    errors=errors if text else None,
                )
                return w_fd, stream
            if spec == subprocess.DEVNULL:
                fd = os.open(os.devnull, os.O_RDONLY if is_input else os.O_WRONLY)
                to_close_parent.append(fd)
                return fd, None
            if spec is None:
                return fallback_fd, None
            if isinstance(spec, int):
                return spec, None
            return spec.fileno(), None

        in_fd, stdin_stream = _open_stream(stdin_spec, is_input=True, fallback_fd=0)
        out_fd, stdout_stream = _open_stream(stdout_spec, is_input=False, fallback_fd=1)
        if stderr_spec == subprocess.STDOUT:
            err_fd, stderr_stream = out_fd, None
        else:
            err_fd, stderr_stream = _open_stream(
                stderr_spec, is_input=False, fallback_fd=2
            )

        env_raw = kwargs.get("env")
        env = (
            {str(k): str(v) for k, v in env_raw.items()}
            if env_raw is not None
            else os.environ.copy()
        )
        cwd_raw = kwargs.get("cwd")
        cwd = str(cwd_raw) if cwd_raw is not None else os.getcwd()
        req = {
            "mode": mode,
            "argv": argv,
            "code": code,
            "env": env,
            "cwd": cwd,
            "start_new_session": start_new_session,
        }

        with self._lock:
            sock_path = self._ensure_started()
            conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                conn.connect(str(sock_path))
                conn.sendmsg(
                    [json.dumps(req).encode("utf-8")],
                    [
                        (
                            socket.SOL_SOCKET,
                            socket.SCM_RIGHTS,
                            array.array("i", [in_fd, out_fd, err_fd]),
                        )
                    ],
                )
                reply, ancdata, _flags, _addr = conn.recvmsg(
                    4096, socket.CMSG_SPACE(array.array("i").itemsize)
                )
            finally:
                conn.close()
                for fd in to_close_parent:
                    with contextlib.suppress(OSError):
                        os.close(fd)

        done_fds: list[int] = []
        for cmsg_level, cmsg_type, cmsg_data in ancdata:
            if cmsg_level == socket.SOL_SOCKET and cmsg_type == socket.SCM_RIGHTS:
                fds = array.array("i")
                fds.frombytes(
                    cmsg_data[: len(cmsg_data) - (len(cmsg_data) % fds.itemsize)]
                )
                done_fds.extend(fds)
        info = json.loads(reply.decode("utf-8"))
        return _ZygoteProcess(
            args=args,
            pid=int(info["pid"]),
            done_r=done_fds[0],
            stdin=stdin_stream,
            stdout=stdout_stream,
            stderr=stderr_stream,
        )

    def close(self) -> None:
        if self._keepalive_w is not None:
            with contextlib.suppress(OSError):
                os.close(self._keepalive_w)
            self._keepalive_w = None
        if self._proc is not None:
            with contextlib.suppress(Exception):
                self._proc.wait(timeout=3.0)
            if self._proc.poll() is None:
                with contextlib.suppress(OSError):
                    self._proc.kill()
                with contextlib.suppress(Exception):
                    self._proc.wait(timeout=2.0)
            self._proc = None
        if self._dir is not None:
            shutil.rmtree(self._dir, ignore_errors=True)
            self._dir = None
            self._sock_path = None


_CLIENT = _ZygoteClient()
atexit.register(_CLIENT.close)


def _classify_command(
    command: Sequence[str], *, allow_cli_main: bool
) -> tuple[str, list[str], str] | None:
    cmd = [str(part) for part in command]
    if len(cmd) < 3:
        return None
    try:
        exe = os.path.normcase(os.path.abspath(cmd[0]))
    except OSError:
        return None
    if exe != _REAL_PYTHON:
        return None
    if cmd[1:] == ["-m", "wgsextract_cli.server.worker"]:
        return "worker", ["wgsextract_cli.server.worker"], ""
    if cmd[1] == "-c":
        return "exec", ["-c", *cmd[3:]], cmd[2]
    if allow_cli_main and cmd[1:3] == ["-m", "wgsextract_cli.main"]:
        return "main", ["wgsextract", *cmd[3:]], ""
    return None


def _can_proxy_kwargs(kwargs: Mapping[str, Any]) -> bool:
    disallowed = {
        "shell",
        "executable",
        "preexec_fn",
        "pass_fds",
        "umask",
        "user",
        "group",
        "extra_groups",
        "pipesize",
    }
    if any(kwargs.get(key) for key in disallowed):
        return False
    for key in ("stdin", "stdout", "stderr"):
        val = kwargs.get(key)
        if val is None or val in (
            subprocess.PIPE,
            subprocess.DEVNULL,
            subprocess.STDOUT,
        ):
            continue
        if isinstance(val, int) or isinstance(val, io.IOBase):
            continue
        if hasattr(val, "fileno"):
            continue
        return False
    return True


def install_warm_server_workers(
    monkeypatch: pytest.MonkeyPatch, *, patch_cli_popen: bool = False
) -> None:
    """Route server worker (and optionally CLI serve) spawns through the warm zygote."""
    if not _POSIX_ZYGOTE_SUPPORTED:
        return

    def fast_spawn_worker(
        command: Sequence[str], **kwargs: Any
    ) -> subprocess.Popen[str]:
        if workspace_activity._standard_desktop_data_dir().is_dir():
            if sys.platform == "win32":
                return _real_spawn_worker(command, **kwargs)
            return cast(
                subprocess.Popen[str],
                _REAL_POPEN(command, start_new_session=True, **kwargs),
            )
        classified = _classify_command(command, allow_cli_main=False)
        if classified is not None and _can_proxy_kwargs(kwargs):
            mode, argv, code = classified
            return cast(
                subprocess.Popen[str],
                _CLIENT.spawn(
                    [str(p) for p in command],
                    mode=mode,
                    argv=argv,
                    code=code,
                    kwargs=kwargs,
                    start_new_session=True,
                ),
            )
        return _real_spawn_worker(command, **kwargs)

    monkeypatch.setattr(server_jobs, "spawn_worker", fast_spawn_worker)

    if patch_cli_popen:

        class _FastPopen:
            __class_getitem__ = classmethod(types.GenericAlias)

            def __new__(cls, command: Any, *args: Any, **kwargs: Any) -> Any:
                if not args and isinstance(command, (list, tuple)):
                    classified = _classify_command(command, allow_cli_main=True)
                    if (
                        classified is not None
                        and classified[0] in ("main", "exec")
                        and _can_proxy_kwargs(kwargs)
                    ):
                        mode, argv, code = classified
                        return _CLIENT.spawn(
                            [str(p) for p in command],
                            mode=mode,
                            argv=argv,
                            code=code,
                            kwargs=kwargs,
                            start_new_session=bool(
                                kwargs.get("start_new_session", False)
                            ),
                        )
                return _REAL_POPEN(command, *args, **kwargs)

        monkeypatch.setattr(subprocess, "Popen", _FastPopen)

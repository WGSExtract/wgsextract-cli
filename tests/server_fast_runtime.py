"""Fast, cross-platform test runtime helpers for server integration suites.

Provides:
- A single-threaded POSIX warm worker zygote that forks real isolated worker
  and CLI subprocesses (real PIDs, real process groups, real pipes/signals)
  without paying Python + package import startup on every job. Falls back to
  real ``subprocess.Popen`` / ``spawn_worker`` on platforms without ``fork``
  and ``SCM_RIGHTS`` (such as Windows).
- ``InProcessMcp``: a cross-platform drop-in for ``tests.server_helpers.Mcp``
  that drives the real ``McpServer`` over in-memory JSON-RPC streams.
- ``install_pixi_lock_cache``: worker-scoped stamp-keyed caching for
  ``pixi_lock.cached_locked_packages``.
"""

from __future__ import annotations

import array
import atexit
import contextlib
import io
import json
import logging
import os
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import weakref
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from queue import Empty, Queue
from typing import Any, BinaryIO, cast

import pytest

from tests.consent_worker import audited_worker, recorded_worker
from tests.smoke_utils import get_cli_command
from wgsextract_cli.core import pixi_lock
from wgsextract_cli.core.config import get_config_path
from wgsextract_cli.server import jobs as server_jobs
from wgsextract_cli.server.jobs import JobManager
from wgsextract_cli.server.mcp_server import McpServer
from wgsextract_cli.server.operations import PathGuard
from wgsextract_cli.server.worker_process import spawn_worker as _real_spawn_worker

_DEFAULT_WORKER_COMMAND = (sys.executable, "-m", "wgsextract_cli.server.worker")
_AUDITED_WORKER_COMMAND = tuple(audited_worker())
_HOLD_WORKER_COMMAND = (
    sys.executable,
    "-c",
    "import sys; sys.stdin.readline(); sys.stdin.readline()",
)

# Explicit command-tuple -> (zygote_mode, payload_extra) registry.
# Dispatch matches full exact argv tuples only (never basenames).
_REGISTERED_WORKERS: dict[tuple[str, ...], tuple[str, dict[str, Any]]] = {
    _DEFAULT_WORKER_COMMAND: ("worker", {}),
    _AUDITED_WORKER_COMMAND: ("worker", {}),
    _HOLD_WORKER_COMMAND: ("hold_worker", {}),
}
_REGISTRY_LOCK = threading.Lock()

_POSIX_ZYGOTE_SUPPORTED = (
    sys.platform != "win32"
    and hasattr(os, "fork")
    and hasattr(socket, "AF_UNIX")
    and hasattr(socket, "SCM_RIGHTS")
)


def hold_worker_command() -> list[str]:
    """A minimal worker command that stays running until cancelled or closed."""
    return list(_HOLD_WORKER_COMMAND)


def catalog_worker_command(catalog: list[dict[str, str]]) -> list[str]:
    """Worker command replacing the reference catalogue in the child process."""
    cmd = [
        sys.executable,
        "-c",
        "from wgsextract_cli.commands.ref import library_commands;"
        f"library_commands.get_available_genomes = lambda: {catalog!r};"
        "from wgsextract_cli.server.worker import main;"
        "raise SystemExit(main())",
    ]
    with _REGISTRY_LOCK:
        _REGISTERED_WORKERS[tuple(cmd)] = ("catalog_worker", {"catalog": catalog})
    return cmd


def recorded_worker_command(
    trace: Path,
    setup: str = "",
    *,
    online_only: Iterable[Path] = (),
    catalog: list[dict[str, str]] | None = None,
    deletion_roots: Iterable[Path] = (),
) -> list[str]:
    """Consent-recording worker command with optional setup and catalogue replacement."""
    online_paths = [Path(p) for p in online_only]
    online_list = [str(p) for p in online_paths]
    deletion_paths = [Path(p) for p in deletion_roots]
    deletion_list = [str(p) for p in deletion_paths]
    setup_parts = [setup] if setup else []
    if catalog is not None:
        setup_parts.append(
            "from wgsextract_cli.commands.ref import library_commands\n"
            f"library_commands.get_available_genomes = lambda: {catalog!r}"
        )
    cmd = recorded_worker(
        trace,
        "\n".join(setup_parts),
        online_only=online_paths,
        deletion_roots=deletion_paths,
    )
    with _REGISTRY_LOCK:
        _REGISTERED_WORKERS[tuple(cmd)] = (
            "recorded_worker",
            {
                "trace": str(trace),
                "setup": setup,
                "online_only": online_list,
                "deletion_roots": deletion_list,
                "catalog": catalog,
            },
        )
    return cmd


def _reset_child_state() -> None:
    """Reset process-global config and logging state in a freshly forked child."""
    from wgsextract_cli.core import config as core_config

    logging.root.handlers.clear()
    core_config.set_config_path(None)
    core_config.settings.clear()
    if "wgsextract_cli.core.dependencies" in sys.modules:
        from wgsextract_cli.core.dependencies import clear_tool_caches

        clear_tool_caches()


def _start_child_coverage() -> Any:
    """Start per-test coverage in a forked zygote child when requested by env."""
    config_file = os.environ.get("COVERAGE_PROCESS_START")
    if not config_file:
        return None
    try:
        import coverage
    except ImportError:
        return None
    cov = coverage.Coverage(config_file=config_file)
    cov._warn_no_data = False
    cov._warn_unimported_source = False
    cov._warn_preimported_source = False
    cov.start()
    return cov


def _run_zygote_child(payload: dict[str, Any]) -> int:
    parent_pid = payload.get("parent_pid")
    if isinstance(parent_pid, int):
        os.getppid = lambda: parent_pid
    os.chdir(payload["cwd"])
    os.environ.clear()
    os.environ.update(payload["env"])
    _reset_child_state()

    cov = _start_child_coverage()
    try:
        mode = payload["mode"]
        if mode == "hold_worker":
            sys.stdin.readline()
            sys.stdin.readline()
            return 0
        if mode == "worker":
            from tests.consent_worker import run_audited_worker

            return run_audited_worker()
        if mode == "catalog_worker":
            from tests.consent_worker import run_audited_worker
            from wgsextract_cli.commands.ref import library_commands

            catalog = payload["catalog"]
            library_mod: Any = library_commands
            library_mod.get_available_genomes = lambda: catalog
            return run_audited_worker()
        if mode == "recorded_worker":
            from tests.consent_worker import _run_recorded_worker
            from wgsextract_cli.commands.ref import library_commands

            setup = payload.get("setup") or ""
            if setup:
                exec(compile(setup, "<recorded-worker-setup>", "exec"), {})
            catalog = payload.get("catalog")
            if catalog is not None:
                library_mod = library_commands
                library_mod.get_available_genomes = lambda: catalog
            return int(
                _run_recorded_worker(
                    payload["trace"],
                    payload["online_only"],
                    payload.get("deletion_roots", []),
                )
            )
        if mode == "cli":
            from wgsextract_cli.main import main as cli_main

            sys.argv = ["wgsextract", *payload["argv"]]
            try:
                cli_main()
            except SystemExit as exc:
                code = exc.code
                if code is None:
                    return 0
                return int(code) if isinstance(code, int) else 1
            return 0
        raise ValueError(f"Unknown zygote mode: {mode!r}")
    finally:
        if cov is not None:
            with contextlib.suppress(Exception):
                cov.stop()
                cov.save()


if sys.platform != "win32":

    def _run_zygote_server(socket_path: str) -> None:
        """Single-threaded warm server process that forks isolated children."""
        # Pre-import heavy modules while strictly single-threaded.
        import tests.consent_worker  # noqa: F401
        import tests.test_online_only_files  # noqa: F401
        import wgsextract_cli.api  # noqa: F401
        import wgsextract_cli.commands.annotate  # noqa: F401
        import wgsextract_cli.commands.bam  # noqa: F401
        import wgsextract_cli.commands.info  # noqa: F401
        import wgsextract_cli.commands.ref.library_commands  # noqa: F401
        import wgsextract_cli.commands.serve  # noqa: F401
        import wgsextract_cli.commands.vcf  # noqa: F401
        import wgsextract_cli.core.ancestry_reference  # noqa: F401
        import wgsextract_cli.core.config  # noqa: F401
        import wgsextract_cli.core.process_registry  # noqa: F401
        import wgsextract_cli.main  # noqa: F401
        import wgsextract_cli.server.http_api  # noqa: F401
        import wgsextract_cli.server.jobs  # noqa: F401
        import wgsextract_cli.server.mcp_server  # noqa: F401
        import wgsextract_cli.server.worker  # noqa: F401
        from wgsextract_cli.server.operations import operations

        operations()

        wakeup_r, wakeup_w = os.pipe()
        os.set_blocking(wakeup_r, False)
        os.set_blocking(wakeup_w, False)
        signal.signal(signal.SIGCHLD, lambda _sig, _frame: None)
        signal.set_wakeup_fd(wakeup_w, warn_on_full_buffer=False)

        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(socket_path)
        os.chmod(socket_path, 0o600)
        server.listen(64)

        # Keepalive fd is inherited stdin (fd 0); when parent dies, EOF wakes us.
        keepalive_fd = sys.stdin.fileno()
        children: dict[int, int] = {}

        def reap_children() -> None:
            while True:
                try:
                    cpid, status = os.waitpid(-1, os.WNOHANG)
                except ChildProcessError:
                    break
                if cpid == 0:
                    break
                exit_code = os.waitstatus_to_exitcode(status)
                st_fd = children.pop(cpid, None)
                if st_fd is not None:
                    with contextlib.suppress(OSError):
                        os.write(st_fd, f"{exit_code}\n".encode())
                    with contextlib.suppress(OSError):
                        os.close(st_fd)

        # Signal readiness to the parent process.
        sys.stdout.write("READY\n")
        sys.stdout.flush()

        try:
            while True:
                try:
                    readable, _, _ = select.select(
                        [server, wakeup_r, keepalive_fd], [], []
                    )
                except InterruptedError:
                    reap_children()
                    continue
                if wakeup_r in readable:
                    with contextlib.suppress(BlockingIOError, OSError):
                        while os.read(wakeup_r, 4096):
                            pass
                    reap_children()
                if keepalive_fd in readable:
                    data = os.read(keepalive_fd, 64)
                    if not data:
                        break
                if server in readable:
                    conn, _ = server.accept()
                    fds_arr = array.array("i")
                    chunks: list[bytes] = []
                    try:
                        msg, ancdata, _flags, _addr = conn.recvmsg(
                            65536, socket.CMSG_SPACE(4 * fds_arr.itemsize)
                        )
                        if msg:
                            chunks.append(msg)
                        for cmsg_level, cmsg_type, cmsg_data in ancdata:
                            if (
                                cmsg_level == socket.SOL_SOCKET
                                and cmsg_type == socket.SCM_RIGHTS
                            ):
                                fds_arr.frombytes(
                                    cmsg_data[
                                        : len(cmsg_data)
                                        - (len(cmsg_data) % fds_arr.itemsize)
                                    ]
                                )
                        while True:
                            more = conn.recv(65536)
                            if not more:
                                break
                            chunks.append(more)
                    finally:
                        conn.close()
                    if len(fds_arr) != 4:
                        for fd in fds_arr:
                            with contextlib.suppress(OSError):
                                os.close(fd)
                        continue
                    in_r, out_w, err_w, status_w = fds_arr
                    payload = json.loads(b"".join(chunks).decode("utf-8"))
                    sys.stdout.flush()
                    sys.stderr.flush()
                    pid = os.fork()
                    if pid == 0:
                        try:
                            signal.set_wakeup_fd(-1)
                            signal.signal(signal.SIGCHLD, signal.SIG_DFL)
                            if payload.get("start_new_session", True):
                                os.setsid()
                            os.dup2(in_r, 0)
                            os.dup2(out_w, 1)
                            os.dup2(err_w, 2)
                            to_close = {
                                in_r,
                                out_w,
                                err_w,
                                status_w,
                                wakeup_r,
                                wakeup_w,
                                server.fileno(),
                                *children.values(),
                            }
                            for fd in to_close:
                                if fd > 2:
                                    with contextlib.suppress(OSError):
                                        os.close(fd)
                            sys.stdin = open(  # noqa: SIM115
                                0, encoding="utf-8", closefd=False
                            )
                            sys.__stdin__ = sys.stdin  # type: ignore[misc]
                            sys.stdout = open(  # noqa: SIM115
                                1, "w", encoding="utf-8", newline="\n", closefd=False
                            )
                            sys.__stdout__ = sys.stdout  # type: ignore[misc]
                            sys.stderr = open(  # noqa: SIM115
                                2, "w", encoding="utf-8", newline="\n", closefd=False
                            )
                            sys.__stderr__ = sys.stderr  # type: ignore[misc]
                            code = _run_zygote_child(payload)
                        except BaseException:
                            import traceback

                            traceback.print_exc()
                            code = 1
                        finally:
                            with contextlib.suppress(Exception):
                                sys.stdout.flush()
                            with contextlib.suppress(Exception):
                                sys.stderr.flush()
                        os._exit(code)
                    else:
                        for fd in (in_r, out_w, err_w):
                            with contextlib.suppress(OSError):
                                os.close(fd)
                        with contextlib.suppress(OSError):
                            os.write(status_w, f"{pid}\n".encode())
                        children[pid] = status_w
                        reap_children()
        finally:
            reap_children()
            for st_fd in children.values():
                with contextlib.suppress(OSError):
                    os.close(st_fd)
            server.close()
            for fd in (wakeup_r, wakeup_w):
                with contextlib.suppress(OSError):
                    os.close(fd)
            with contextlib.suppress(OSError):
                os.unlink(socket_path)


class _ZygoteProcess:
    """Popen-compatible handle for a real process forked by the warm zygote."""

    def __init__(
        self,
        args: Sequence[str],
        pid: int,
        status_r: int,
        stdin: Any,
        stdout: Any,
        stderr: Any,
    ) -> None:
        self.args = list(args)
        self.pid = pid
        self.stdin = stdin
        self.stdout = stdout
        self.stderr = stderr
        self.returncode: int | None = None
        self._status_r: int | None = status_r
        self._buf = b""
        self._lock = threading.Lock()
        self._waiters = 0

    def _maybe_close_status_locked(self) -> None:
        if (
            self.returncode is not None
            and self._waiters == 0
            and self._status_r is not None
        ):
            fd = self._status_r
            self._status_r = None
            with contextlib.suppress(OSError):
                os.close(fd)

    def _try_read_exit_locked(self) -> int | None:
        if self.returncode is not None:
            self._maybe_close_status_locked()
            return self.returncode
        fd = self._status_r
        if fd is None:
            return self.returncode
        while b"\n" not in self._buf:
            try:
                ready, _, _ = select.select([fd], [], [], 0.0)
            except InterruptedError:
                continue
            if not ready:
                return None
            chunk = os.read(fd, 64)
            if not chunk:
                break
            self._buf += chunk
        line = self._buf.split(b"\n", 1)[0].strip()
        self.returncode = int(line) if line else -1
        self._maybe_close_status_locked()
        return self.returncode

    def poll(self) -> int | None:
        with self._lock:
            return self._try_read_exit_locked()

    def wait(self, timeout: float | None = None) -> int:
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            with self._lock:
                code = self._try_read_exit_locked()
                if code is not None:
                    return code
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise subprocess.TimeoutExpired(self.args, timeout or 0.0)
                fd = self._status_r
                if fd is None:
                    assert self.returncode is not None
                    return self.returncode
                self._waiters += 1
            try:
                select.select([fd], [], [], remaining)
            except InterruptedError:
                pass
            finally:
                with self._lock:
                    self._waiters -= 1
                    self._maybe_close_status_locked()

    def send_signal(self, sig: int) -> None:
        if self.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(self.pid, sig)

    def terminate(self) -> None:
        self.send_signal(signal.SIGTERM)

    def kill(self) -> None:
        if sys.platform != "win32":
            self.send_signal(signal.SIGKILL)
        else:
            self.terminate()

    def __enter__(self) -> _ZygoteProcess:
        return self

    def __exit__(self, *exc: object) -> None:
        for stream in (self.stdin, self.stdout, self.stderr):
            _close_stream(stream)
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            self.wait(timeout=30)


class _ZygoteClient:
    """Manages one warm zygote process per pytest worker."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._tmpdir: str | None = None
        self._sock_path: str | None = None
        atexit.register(self.close)

    def _ensure_started(self) -> str:
        with self._lock:
            if (
                self._proc is not None
                and self._proc.poll() is None
                and self._sock_path is not None
            ):
                return self._sock_path
            self._cleanup_locked()
            tmpdir = tempfile.mkdtemp(prefix="wgse-zyg-")
            os.chmod(tmpdir, 0o700)
            sock_path = os.path.join(tmpdir, "z.sock")
            # Keep the long-lived zygote server untraced; each forked child
            # starts per-test coverage from payload["env"] instead.
            zygote_env = {
                key: value
                for key, value in os.environ.items()
                if key not in {"COVERAGE_PROCESS_START", "COVERAGE_PROCESS_CONFIG"}
            }
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "tests.server_fast_runtime",
                    "--zygote",
                    sock_path,
                ],
                cwd=str(Path(__file__).resolve().parents[1]),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=None,
                text=True,
                encoding="utf-8",
                env=zygote_env,
            )
            assert proc.stdout is not None
            ready = proc.stdout.readline().strip()
            if ready != "READY":
                proc.kill()
                proc.wait(timeout=5)
                shutil.rmtree(tmpdir, ignore_errors=True)
                raise RuntimeError(f"Warm worker zygote failed to start: {ready!r}")
            self._proc = proc
            self._tmpdir = tmpdir
            self._sock_path = sock_path
            return sock_path

    def spawn(
        self,
        args: Sequence[str],
        mode: str,
        extra: dict[str, Any],
        *,
        stdin: Any = subprocess.PIPE,
        stdout: Any = subprocess.PIPE,
        stderr: Any = subprocess.PIPE,
        text: bool = True,
        encoding: str | None = "utf-8",
        errors: str | None = None,
        start_new_session: bool = True,
    ) -> _ZygoteProcess:
        if sys.platform == "win32":
            raise RuntimeError("POSIX zygote is unsupported on Windows")
        sock_path = self._ensure_started()
        close_in_parent: list[int] = []
        parent_stdin: Any = None
        parent_stdout: Any = None
        parent_stderr: Any = None

        def _prep_in(spec: Any) -> int:
            nonlocal parent_stdin
            if spec == subprocess.PIPE:
                r_fd, w_fd = os.pipe()
                close_in_parent.append(r_fd)
                parent_stdin = (
                    os.fdopen(w_fd, "w", encoding=encoding or "utf-8", errors=errors)
                    if text
                    else os.fdopen(w_fd, "wb")
                )
                return r_fd
            if spec == subprocess.DEVNULL or spec is None:
                fd = os.open(os.devnull, os.O_RDONLY)
                close_in_parent.append(fd)
                return fd
            return int(spec.fileno())

        def _prep_out(spec: Any, is_err: bool) -> int:
            nonlocal parent_stdout, parent_stderr
            if spec == subprocess.PIPE:
                r_fd, w_fd = os.pipe()
                close_in_parent.append(w_fd)
                handle = (
                    os.fdopen(r_fd, "r", encoding=encoding or "utf-8", errors=errors)
                    if text
                    else os.fdopen(r_fd, "rb")
                )
                if is_err:
                    parent_stderr = handle
                else:
                    parent_stdout = handle
                return w_fd
            if spec == subprocess.DEVNULL or spec is None:
                fd = os.open(os.devnull, os.O_WRONLY)
                close_in_parent.append(fd)
                return fd
            return int(spec.fileno())

        in_r = _prep_in(stdin)
        out_w = _prep_out(stdout, False)
        err_w = _prep_out(stderr, True)
        status_r, status_w = os.pipe()
        close_in_parent.append(status_w)

        payload = json.dumps(
            {
                "mode": mode,
                "cwd": os.getcwd(),
                "env": dict(os.environ),
                "parent_pid": os.getpid(),
                "start_new_session": start_new_session,
                **extra,
            }
        ).encode("utf-8")

        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.connect(sock_path)
                fds = array.array("i", [in_r, out_w, err_w, status_w])
                chunk = payload[:65536]
                conn.sendmsg(
                    [chunk], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, fds.tobytes())]
                )
                if len(payload) > 65536:
                    conn.sendall(payload[65536:])
                conn.shutdown(socket.SHUT_WR)
        finally:
            for fd in close_in_parent:
                with contextlib.suppress(OSError):
                    os.close(fd)

        # Read child PID from status pipe.
        buf = b""
        while b"\n" not in buf:
            piece = os.read(status_r, 64)
            if not piece:
                os.close(status_r)
                raise RuntimeError(
                    "Warm worker zygote exited before reporting child PID"
                )
            buf += piece
        pid_line, remainder = buf.split(b"\n", 1)
        proc = _ZygoteProcess(
            args,
            int(pid_line.strip()),
            status_r,
            parent_stdin,
            parent_stdout,
            parent_stderr,
        )
        proc._buf = remainder
        return proc

    def _cleanup_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None:
            if proc.stdin is not None:
                with contextlib.suppress(OSError):
                    proc.stdin.close()
            if proc.stdout is not None:
                with contextlib.suppress(OSError):
                    proc.stdout.close()
            if proc.poll() is None:
                with contextlib.suppress(OSError):
                    proc.terminate()
                with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                    proc.wait(timeout=3)
                if proc.poll() is None:
                    with contextlib.suppress(OSError):
                        proc.kill()
                    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                        proc.wait(timeout=3)
        if self._tmpdir is not None:
            shutil.rmtree(self._tmpdir, ignore_errors=True)
            self._tmpdir = None
        self._sock_path = None

    def close(self) -> None:
        with self._lock:
            self._cleanup_locked()


_ZYGOTE = _ZygoteClient() if _POSIX_ZYGOTE_SUPPORTED else None


def install_fast_server_workers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Route registered worker commands through the warm POSIX zygote."""
    if _ZYGOTE is None:
        return
    zygote = _ZYGOTE

    def _fast_spawn_worker(
        command: Sequence[str], **kwargs: Any
    ) -> subprocess.Popen[str]:
        cmd_tuple = tuple(command)
        with _REGISTRY_LOCK:
            spec = _REGISTERED_WORKERS.get(cmd_tuple)
        if spec is None:
            return _real_spawn_worker(command, **kwargs)
        mode, extra = spec
        return zygote.spawn(  # type: ignore[return-value]
            command,
            mode,
            extra,
            stdin=kwargs.get("stdin"),
            stdout=kwargs.get("stdout"),
            stderr=kwargs.get("stderr"),
            text=bool(
                kwargs.get("text") or kwargs.get("encoding") or kwargs.get("errors")
            ),
            encoding=kwargs.get("encoding"),
            errors=kwargs.get("errors"),
            start_new_session=True,
        )

    monkeypatch.setattr(server_jobs, "spawn_worker", _fast_spawn_worker)


def _close_stream(stream: Any) -> None:
    if stream is not None:
        with contextlib.suppress(OSError, ValueError):
            stream.close()


def _decode_stream_bytes(data: bytes, *, text: bool) -> Any:
    if not text:
        return data
    return io.TextIOWrapper(io.BytesIO(data), encoding="utf-8").read()


def spawn_cli_process(
    argv: Sequence[str],
    *,
    stdin: Any = None,
    stdout: Any = subprocess.PIPE,
    stderr: Any = subprocess.PIPE,
    text: bool = True,
    encoding: str | None = "utf-8",
) -> Any:
    """Launch a ``wgsextract`` CLI process via the warm zygote on POSIX.

    Shutdown and interpreter-finalization regressions must use real
    ``subprocess.Popen`` rather than this helper because zygote children
    exit via ``os._exit``.
    """
    if _ZYGOTE is not None:
        return _ZYGOTE.spawn(
            ["wgsextract", *argv],
            "cli",
            {"argv": list(argv)},
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            text=text,
            encoding=encoding,
            start_new_session=False,
        )
    return subprocess.Popen(
        [*get_cli_command(), *argv],
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        text=text,
        encoding=encoding if text else None,
    )


def _communicate_zygote_process(
    proc: _ZygoteProcess,
    argv: Sequence[str],
    *,
    input_data: bytes | str | None,
    text: bool,
    timeout: float,
) -> subprocess.CompletedProcess[Any]:
    """Transfer input, drain output, and wait under one shared deadline.

    On timeout or interruption, kills and reaps the child with a bounded wait
    before closing streams and propagating.
    """
    if sys.platform == "win32":
        raise RuntimeError("POSIX zygote is unsupported on Windows")
    deadline = time.monotonic() + timeout
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    cmd = ["wgsextract", *argv]

    stdin_stream = proc.stdin
    stdout_stream = proc.stdout
    stderr_stream = proc.stderr

    input_view = (
        memoryview(
            input_data.encode("utf-8")
            if isinstance(input_data, str)
            else bytes(input_data)
        )
        if input_data is not None
        else None
    )
    input_offset = 0

    read_streams: dict[int, tuple[Any, list[bytes]]] = {}
    write_fds: list[int] = []

    try:
        if stdout_stream is not None:
            out_fd = stdout_stream.fileno()
            os.set_blocking(out_fd, False)
            read_streams[out_fd] = (stdout_stream, out_chunks)
        if stderr_stream is not None:
            err_fd = stderr_stream.fileno()
            os.set_blocking(err_fd, False)
            read_streams[err_fd] = (stderr_stream, err_chunks)
        if stdin_stream is not None:
            if input_view is None or len(input_view) == 0:
                _close_stream(stdin_stream)
                stdin_stream = None
            else:
                in_fd = stdin_stream.fileno()
                os.set_blocking(in_fd, False)
                write_fds.append(in_fd)

        while read_streams or write_fds:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(
                    cmd,
                    timeout,
                    output=b"".join(out_chunks),
                    stderr=b"".join(err_chunks),
                )
            try:
                ready_r, ready_w, _ = select.select(
                    list(read_streams), write_fds, [], remaining
                )
            except InterruptedError:
                continue
            if not ready_r and not ready_w:
                raise subprocess.TimeoutExpired(
                    cmd,
                    timeout,
                    output=b"".join(out_chunks),
                    stderr=b"".join(err_chunks),
                )

            for fd in ready_w:
                assert input_view is not None
                chunk = input_view[input_offset : input_offset + 32768]
                try:
                    written = os.write(fd, chunk)
                except BlockingIOError:
                    continue
                except OSError:
                    write_fds.remove(fd)
                    _close_stream(stdin_stream)
                    stdin_stream = None
                    continue
                input_offset += written
                if input_offset >= len(input_view):
                    write_fds.remove(fd)
                    _close_stream(stdin_stream)
                    stdin_stream = None

            for fd in ready_r:
                stream, target = read_streams[fd]
                try:
                    data = os.read(fd, 32768)
                except BlockingIOError:
                    continue
                except OSError:
                    read_streams.pop(fd, None)
                    _close_stream(stream)
                    continue
                if not data:
                    read_streams.pop(fd, None)
                    _close_stream(stream)
                else:
                    target.append(data)

        remaining = max(0.0, deadline - time.monotonic())
        try:
            code = proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            raise subprocess.TimeoutExpired(
                cmd,
                timeout,
                output=b"".join(out_chunks),
                stderr=b"".join(err_chunks),
            ) from None
        return subprocess.CompletedProcess(
            cmd,
            code,
            _decode_stream_bytes(b"".join(out_chunks), text=text),
            _decode_stream_bytes(b"".join(err_chunks), text=text),
        )
    finally:
        if proc.poll() is None:
            proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                proc.wait(timeout=5.0)
        for stream in (stdin_stream, stdout_stream, stderr_stream):
            _close_stream(stream)


def run_cli_process(
    argv: Sequence[str],
    *,
    input_data: bytes | str | None = None,
    text: bool = True,
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[Any]:
    """Run a ``wgsextract`` CLI invocation via the warm zygote on POSIX."""
    if _ZYGOTE is None or sys.platform == "win32":
        return subprocess.run(
            [*get_cli_command(), *argv],
            input=input_data,
            capture_output=True,
            text=text,
            encoding="utf-8" if text else None,
            timeout=timeout,
            check=False,
        )
    proc = _ZYGOTE.spawn(
        ["wgsextract", *argv],
        "cli",
        {"argv": list(argv)},
        stdin=subprocess.PIPE if input_data is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=False,
        encoding=None,
        start_new_session=False,
    )
    return _communicate_zygote_process(
        proc, argv, input_data=input_data, text=text, timeout=timeout
    )


class _ByteLineStream(io.RawIOBase):
    """Thread-safe blocking binary line stream for ``McpServer.serve``."""

    def __init__(self) -> None:
        self._queue: Queue[bytes | None] = Queue()
        self._eof = False

    def put_line(self, line: str) -> None:
        self._queue.put((line + "\n").encode("utf-8"))

    def finish(self) -> None:
        self._queue.put(None)

    def readline(self, size: int | None = -1) -> bytes:
        if self._eof:
            return b""
        item = self._queue.get()
        if item is None:
            self._eof = True
            return b""
        return item


class _JsonLineWriter(io.StringIO):
    """Captures JSON-RPC lines emitted by ``McpServer`` onto a queue."""

    def __init__(self, messages: Queue[dict[str, Any]]) -> None:
        super().__init__()
        self._messages = messages
        self._buf = ""

    def write(self, s: str) -> int:
        self._buf += s
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            if line:
                self._messages.put(json.loads(line))
        return len(s)

    def flush(self) -> None:
        pass


def _mcp_shutdown_complete(
    thread: threading.Thread,
    closed_event: threading.Event,
    server: McpServer,
) -> bool:
    if thread.is_alive() or not closed_event.is_set():
        return False
    with server._calls_lock:
        return not any(call_thread.is_alive() for call_thread in server._threads)


def _cleanup_mcp_state_dir(
    state_dir: Path,
    thread: threading.Thread,
    closed_event: threading.Event,
    server: McpServer,
) -> None:
    if _mcp_shutdown_complete(thread, closed_event, server):
        shutil.rmtree(state_dir, ignore_errors=True)


class InProcessMcp:
    """Drop-in replacement for ``tests.server_helpers.Mcp`` driving ``McpServer``
    directly in-process (cross-platform, zero MCP subprocess startup)."""

    def __init__(self, *args: str) -> None:
        roots: list[Path] = []
        allow_jobs = False
        allow_destructive = False
        it = iter(args)
        for arg in it:
            if arg == "--allow":
                roots.append(Path(next(it)))
            elif arg == "--allow-jobs":
                allow_jobs = True
            elif arg == "--allow-destructive":
                allow_destructive = True
            else:
                raise ValueError(f"Unsupported InProcessMcp argument: {arg!r}")

        self._state_dir = Path(tempfile.mkdtemp(prefix="wgse-mcp-"))
        self._serve_error: BaseException | None = None
        self._manager = JobManager(
            self._state_dir / "jobs",
            config_path=get_config_path(),
            ephemeral=True,
            allowed=roots,
        )
        self._messages: Queue[dict[str, Any]] = Queue()
        self._in_stream = _ByteLineStream()
        self._out_stream = _JsonLineWriter(self._messages)
        self._server = McpServer(
            self._manager,
            PathGuard(roots, allow_destructive=allow_destructive),
            allow_jobs=allow_jobs,
            stdout=self._out_stream,
        )
        self._thread = threading.Thread(target=self._run_server, daemon=True)
        self._finalizer = weakref.finalize(
            self,
            _cleanup_mcp_state_dir,
            self._state_dir,
            self._thread,
            self._manager._shutdown._closed,
            self._server,
        )
        self._thread.start()
        self.next_id = 0
        reply = self.request(
            "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}}
        )
        assert reply["result"]["protocolVersion"] == "2025-06-18"
        self.send({"method": "notifications/initialized"})

    @property
    def state_dir(self) -> Path:
        return self._state_dir

    def _run_server(self) -> None:
        try:
            self._server.serve(cast(BinaryIO, self._in_stream))
        except BaseException as exc:
            self._serve_error = exc

    def send(self, message: dict[str, Any]) -> None:
        self._in_stream.put_line(json.dumps({"jsonrpc": "2.0", **message}))

    def request(self, method: str, params: Any) -> dict[str, Any]:
        self.next_id += 1
        self.send({"id": self.next_id, "method": method, "params": params})
        while True:
            try:
                message = self._messages.get(timeout=300)
            except Empty:
                raise AssertionError(f"no reply to {method}") from None
            if message.get("id") == self.next_id:
                return message

    def call(self, name: str, **arguments: Any) -> dict[str, Any]:
        reply = self.request("tools/call", {"name": name, "arguments": arguments})
        return reply.get("result") or reply

    def close(self, timeout: float = 60.0) -> int:
        deadline = time.monotonic() + timeout
        self._in_stream.finish()

        remaining = max(0.0, deadline - time.monotonic())
        self._thread.join(timeout=remaining)
        if self._thread.is_alive():
            raise TimeoutError(
                f"InProcessMcp server thread did not stop within {timeout}s"
            )

        if not self._manager._shutdown.requested.is_set():
            self._manager.begin_shutdown()
        closed_event = self._manager._shutdown._closed
        remaining = max(0.0, deadline - time.monotonic())
        if not closed_event.wait(timeout=remaining):
            raise TimeoutError(
                f"InProcessMcp manager shutdown did not finish within {timeout}s"
            )

        with self._server._calls_lock:
            call_threads = tuple(self._server._threads)
        for call_thread in call_threads:
            remaining = max(0.0, deadline - time.monotonic())
            call_thread.join(timeout=remaining)
            if call_thread.is_alive():
                raise TimeoutError(
                    f"InProcessMcp tool call thread did not stop within {timeout}s"
                )

        self._finalizer.detach()
        shutil.rmtree(self._state_dir, ignore_errors=True)
        if self._serve_error is not None:
            raise self._serve_error
        return 0


_REAL_CACHED_LOCKED_PACKAGES = pixi_lock.cached_locked_packages
_PIXI_LOCK_CACHE: dict[
    tuple[Path, pixi_lock.FileStamp], dict[tuple[str, str], frozenset[str]]
] = {}


def install_pixi_lock_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cache parsed Pixi lockfile packages by (resolved path, file stamp) per worker."""

    def _cached(
        path: Path, stamp: pixi_lock.FileStamp
    ) -> dict[tuple[str, str], frozenset[str]]:
        key = (path.resolve(), stamp)
        cached = _PIXI_LOCK_CACHE.get(key)
        if cached is not None:
            return cached
        result = _REAL_CACHED_LOCKED_PACKAGES(path, stamp)
        _PIXI_LOCK_CACHE[key] = result
        return result

    _cached.cache_clear = _REAL_CACHED_LOCKED_PACKAGES.cache_clear  # type: ignore[attr-defined]
    monkeypatch.setattr(pixi_lock, "cached_locked_packages", _cached)


@pytest.fixture(autouse=False)
def fast_server_workers(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    install_fast_server_workers(monkeypatch)
    yield


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--zygote" and sys.platform != "win32":
        _run_zygote_server(sys.argv[2])

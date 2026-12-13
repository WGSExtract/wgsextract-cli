"""In-process execution for CLI child invocations and atomic aligner-index caches.

Intercepts only exact-path invocations at ``ProcessRegistry.spawn`` so every
production ``benchmark`` / ``run_command`` / ``ChunkedAlignment`` code path
runs unchanged while avoiding redundant Python startups and repeated identical
``bwa index`` / ``minimap2 -d`` builds across tests.
"""

from __future__ import annotations

import contextvars
import copy
import hashlib
import io
import json
import logging
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import traceback
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import Any

import pytest

from tests.prepared_data import cacheable_tool, copy_prepared, prepared_files
from wgsextract_cli.core import config, execution_context, process_registry, stop
from wgsextract_cli.core._context_state import ConfigState
from wgsextract_cli.core.alignment import bwa_index
from wgsextract_cli.core.workspace_activity import WORKSPACE_LEASE_ARGUMENT

_REAL_PYTHON = os.path.normcase(os.path.abspath(sys.executable))
_REAL_PYTHON_PATH = Path(sys.executable).resolve()
_CLI_MODULES = frozenset({"wgsextract_cli", "wgsextract_cli.main"})
_HELPER_IDENTITY = Path(__file__).read_bytes()
_BWA_INDEX_SUFFIXES = bwa_index.INDEX_SUFFIXES


class _CompletedProcess:
    """Minimal Popen-compatible handle for synchronous in-process execution."""

    def __init__(
        self,
        args: list[str],
        returncode: int,
        stdout: Any = None,
        stderr: Any = None,
        *,
        stdout_data: str | bytes | None = None,
        stderr_data: str | bytes | None = None,
    ) -> None:
        self.args = args
        self.pid = 0
        self.returncode: int | None = returncode
        self.stdin: Any = None
        self.stdout = stdout
        self.stderr = stderr
        self._stdout_data = stdout_data
        self._stderr_data = stderr_data

    def poll(self) -> int | None:
        return self.returncode

    def _internal_poll(self, *_args: Any, **_kwargs: Any) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        assert self.returncode is not None
        return self.returncode

    def communicate(
        self, input: Any = None, timeout: float | None = None
    ) -> tuple[Any, Any]:
        del input, timeout
        return self._stdout_data, self._stderr_data

    def terminate(self) -> None:
        pass

    def kill(self) -> None:
        pass


def _resolve_executable(
    program: str, env: Mapping[str, str] | None = None
) -> str | None:
    """Resolve ``program`` against ``env['PATH']`` (never matching by basename alone)."""
    path_env = env.get("PATH") if env is not None else None
    if (
        os.path.isabs(program)
        or os.sep in program
        or (os.altsep and os.altsep in program)
    ):
        candidate = os.path.abspath(program)
        return candidate if os.path.isfile(candidate) else None
    found = shutil.which(program, path=path_env)
    return os.path.abspath(found) if found else None


def _matches_executable(
    program: str, expected: str | None, env: Mapping[str, str] | None = None
) -> bool:
    if expected is None:
        return False
    resolved = _resolve_executable(program, env)
    if resolved is None:
        return False
    return os.path.normcase(resolved) == os.path.normcase(os.path.abspath(expected))


def _is_wgsextract_cli_command(cmd: Sequence[str]) -> bool:
    """Match only the exact running Python interpreter invoking ``wgsextract_cli``."""
    if len(cmd) < 3 or cmd[1] != "-m" or cmd[2] not in _CLI_MODULES:
        return False
    program = cmd[0]
    if not (
        os.path.isabs(program)
        or os.sep in program
        or (os.altsep and os.altsep in program)
    ):
        return False
    try:
        return Path(program).resolve() == _REAL_PYTHON_PATH
    except OSError:
        return False


def _write_all_fd(fd: int, data: bytes) -> None:
    view = memoryview(data)
    offset = 0
    while offset < len(view):
        offset += os.write(fd, view[offset:])


def _is_regular_file_fd(fd: int) -> bool:
    try:
        return stat.S_ISREG(os.fstat(fd).st_mode)
    except OSError:
        return False


def _file_object_fd(target: Any) -> int | None:
    fileno = getattr(target, "fileno", None)
    if not callable(fileno):
        return None
    try:
        fd = fileno()
    except (OSError, ValueError, io.UnsupportedOperation):
        return None
    return fd if isinstance(fd, int) else None


def _start_fd_drain(fd: int, raw: bytes) -> None:
    try:
        duped = os.dup(fd)
    except OSError:
        return

    def _drain() -> None:
        try:
            _write_all_fd(duped, raw)
        except OSError:
            pass
        finally:
            with suppress(OSError):
                os.close(duped)

    try:
        execution_context.context_thread(
            _drain, name="in-process-cli-drain", daemon=True
        ).start()
    except BaseException:
        with suppress(OSError):
            os.close(duped)
        raise


def _deliver_stream(
    target: Any, content: str, *, text: bool, fallback_stream: Any
) -> tuple[Any, str | bytes | None]:
    """Deliver captured stdout/stderr text to a ``Popen`` stream target."""
    if target == subprocess.PIPE:
        data: str | bytes = content if text else content.encode("utf-8")
        stream: Any = (
            io.StringIO(content) if text else io.BytesIO(content.encode("utf-8"))
        )
        return stream, data
    if target == subprocess.DEVNULL:
        return None, None
    if target is None:
        if content and fallback_stream is not None:
            with suppress(OSError, ValueError):
                fallback_stream.write(content)
                fallback_stream.flush()
        return None, None
    raw = content.encode("utf-8")
    if isinstance(target, int):
        if not raw:
            return None, None
        if _is_regular_file_fd(target):
            with suppress(OSError):
                _write_all_fd(target, raw)
            return None, None
        _start_fd_drain(target, raw)
        return None, None
    if hasattr(target, "write"):
        if not content:
            return None, None
        fd = _file_object_fd(target)
        if fd is not None and not _is_regular_file_fd(fd):
            with suppress(OSError):
                if hasattr(target, "flush"):
                    target.flush()
            encoding = (
                getattr(target, "encoding", None)
                if isinstance(target, io.TextIOBase)
                else None
            )
            payload = content.encode(encoding or "utf-8") if encoding else raw
            _start_fd_drain(fd, payload)
            return None, None
        is_text = isinstance(target, io.TextIOBase) or (
            text and "b" not in getattr(target, "mode", "")
        )
        with suppress(OSError):
            target.write(content if is_text else raw)
            if hasattr(target, "flush"):
                target.flush()
    return None, None


@contextmanager
def _capture_stdio_fds() -> Iterator[list[str]]:
    """Redirect OS fds 1/2 and ``sys.stdout``/``sys.stderr`` to temp files.

    Captures Python writes, direct fd 1/2 writes, and output from native child
    processes inheriting stdout/stderr, while keeping real file descriptors on
    ``sys.stdout`` and ``sys.stderr`` so ``stdout_reserved()`` exercises its
    production fd-redirection path.
    """
    captured = ["", ""]
    saved_py_stdout = sys.stdout
    saved_py_stderr = sys.stderr
    for stream in (saved_py_stdout, saved_py_stderr, sys.__stdout__, sys.__stderr__):
        if stream is not None:
            with suppress(OSError, ValueError):
                stream.flush()

    with (
        tempfile.TemporaryFile(mode="w+b") as out_tmp,
        tempfile.TemporaryFile(mode="w+b") as err_tmp,
    ):
        saved_fd1 = os.dup(1)
        saved_inh1 = os.get_inheritable(1)
        try:
            saved_fd2 = os.dup(2)
            saved_inh2 = os.get_inheritable(2)
        except BaseException:
            os.close(saved_fd1)
            raise
        py_out: Any = None
        py_err: Any = None
        try:
            os.dup2(out_tmp.fileno(), 1)
            os.dup2(err_tmp.fileno(), 2)
            py_out = open(  # noqa: SIM115
                1, "w", encoding="utf-8", errors="replace", closefd=False
            )
            py_err = open(  # noqa: SIM115
                2, "w", encoding="utf-8", errors="replace", closefd=False
            )
            sys.stdout = py_out
            sys.stderr = py_err
            yield captured
        finally:
            for stream in (
                sys.stdout,
                sys.stderr,
                py_out,
                py_err,
                sys.__stdout__,
                sys.__stderr__,
            ):
                if stream is not None:
                    with suppress(OSError, ValueError):
                        stream.flush()
            sys.stdout = saved_py_stdout
            sys.stderr = saved_py_stderr
            for stream in (py_out, py_err):
                if stream is not None:
                    with suppress(OSError, ValueError):
                        stream.close()
            try:
                os.dup2(saved_fd1, 1, inheritable=saved_inh1)
            finally:
                try:
                    os.dup2(saved_fd2, 2, inheritable=saved_inh2)
                finally:
                    os.close(saved_fd1)
                    os.close(saved_fd2)
            out_tmp.seek(0)
            err_tmp.seek(0)
            out_reader = io.TextIOWrapper(
                out_tmp, encoding="utf-8", errors="replace", newline=None
            )
            try:
                captured[0] = out_reader.read()
            finally:
                out_reader.detach()
            err_reader = io.TextIOWrapper(
                err_tmp, encoding="utf-8", errors="replace", newline=None
            )
            try:
                captured[1] = err_reader.read()
            finally:
                err_reader.detach()


def _strip_parent_pid(argv: Sequence[str]) -> tuple[list[str], str | None]:
    """Strip ``--parent-pid`` (parent is this process) and extract workspace lease."""
    admitted_by: str | None = None
    cleaned: list[str] = []
    i = 0
    while i < len(argv):
        token = argv[i]
        if i == 0 and token.startswith(WORKSPACE_LEASE_ARGUMENT):
            admitted_by = token[len(WORKSPACE_LEASE_ARGUMENT) :]
            i += 1
            continue
        if token == "--parent-pid" and i + 1 < len(argv):
            i += 2
            continue
        if token.startswith("--parent-pid="):
            i += 1
            continue
        cleaned.append(token)
        i += 1
    return cleaned, admitted_by


def _fresh_child_context() -> contextvars.Context:
    """Create a fresh ContextVar context like a subprocess, keeping only the
    read-only packaged microarray template cache when active."""
    ctx = contextvars.Context()
    ctx.run(
        execution_context.execution.set,
        execution_context.ExecutionContext(config=ConfigState()),
    )
    revisions_mod = sys.modules.get("wgsextract_cli.core.microarray.revisions")
    if revisions_mod is not None:
        cache_var = getattr(revisions_mod, "_TEMPLATE_ID_CACHE", None)
        if isinstance(cache_var, contextvars.ContextVar):
            cached = cache_var.get()
            if cached is not None:
                ctx.run(cache_var.set, cached)
    return ctx


def run_cli_in_process(
    args: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    cwd: str | os.PathLike[str] | None = None,
    stdin_str: str | None = None,
    admitted_by: str | None = None,
) -> tuple[int, str, str]:
    """Execute ``wgsextract_cli.main.main`` in-process, returning ``(code, stdout, stderr)``.

    Isolates ``ExecutionContext``, config path/settings, ContextVars, ``sys.argv``,
    ``cwd``, ``os.environ``, ``sys.stdin``, OS fds 1/2, root logging state,
    signal handlers, and complete ``stop`` state to match a fresh subprocess.
    """
    from wgsextract_cli import main as cli_main_mod

    cleaned_argv, parsed_lease = _strip_parent_pid(args)
    lease = admitted_by if admitted_by is not None else parsed_lease
    is_main_thread = threading.current_thread() is threading.main_thread()

    with config._load_lock:
        saved_process_config = (
            config._PROCESS_CONFIG.path,
            copy.deepcopy(config._PROCESS_CONFIG.values),
            config._PROCESS_CONFIG.loaded,
        )
    saved_argv = list(sys.argv)
    saved_stdin = sys.stdin
    synthetic_stdin = io.StringIO(stdin_str) if stdin_str is not None else None
    saved_signals: dict[signal.Signals, Any] = (
        {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
        if is_main_thread
        else {}
    )
    saved_stop_state = (stop.signum, stop._delivered, stop._installed)
    root_logger = logging.getLogger()
    saved_handlers = list(root_logger.handlers)
    saved_level = root_logger.level
    saved_filters = list(root_logger.filters)
    saved_disabled = root_logger.disabled
    saved_propagate = root_logger.propagate
    saved_manager_disable = root_logger.manager.disable
    saved_emitted = root_logger.manager.emittedNoHandlerWarning
    saved_cwd = os.getcwd()
    saved_env = dict(os.environ)

    def _restore() -> None:
        sys.argv[:] = saved_argv
        sys.stdin = saved_stdin
        if synthetic_stdin is not None:
            synthetic_stdin.close()
        for handler in list(root_logger.handlers):
            if handler not in saved_handlers:
                root_logger.removeHandler(handler)
                with suppress(Exception):
                    handler.flush()
                with suppress(Exception):
                    handler.close()
        root_logger.handlers[:] = saved_handlers
        root_logger.filters[:] = saved_filters
        root_logger.disabled = saved_disabled
        root_logger.propagate = saved_propagate
        root_logger.manager.emittedNoHandlerWarning = saved_emitted
        logging.disable(saved_manager_disable)
        root_logger.setLevel(saved_level)
        stop.signum, stop._delivered, stop._installed = saved_stop_state
        for sig, handler in saved_signals.items():
            signal.signal(sig, handler)
        with suppress(OSError):
            if os.getcwd() != saved_cwd:
                os.chdir(saved_cwd)
        for key in list(os.environ):
            if key not in saved_env:
                os.environ.pop(key, None)
        for key, value in saved_env.items():
            if os.environ.get(key) != value:
                os.environ[key] = value
        with config._load_lock:
            config._PROCESS_CONFIG.path = saved_process_config[0]
            config._PROCESS_CONFIG.values.clear()
            config._PROCESS_CONFIG.values.update(saved_process_config[1])
            config._PROCESS_CONFIG.loaded = saved_process_config[2]

    with ExitStack() as stack:
        stack.callback(_restore)
        if env is not None:
            for key in list(os.environ):
                if key not in env:
                    os.environ.pop(key, None)
            for key, value in env.items():
                if os.environ.get(key) != value:
                    os.environ[key] = value
        if cwd is not None:
            os.chdir(cwd)
        sys.argv = [
            getattr(cli_main_mod, "__file__", None) or "wgsextract",
            *cleaned_argv,
        ]
        if synthetic_stdin is not None:
            sys.stdin = synthetic_stdin
        # Detach caller handlers before configure_logging()'s basicConfig(force=True)
        # can remove and close them.
        root_logger.handlers.clear()
        stop.reset()

        code = 0
        ctx = _fresh_child_context()
        with _capture_stdio_fds() as captured:
            try:
                if lease is None:
                    ctx.run(cli_main_mod.main, cleaned_argv)
                else:
                    ctx.run(cli_main_mod.main, cleaned_argv, admitted_by=lease)
            except SystemExit as exc:
                if exc.code is None:
                    code = 0
                elif isinstance(exc.code, int):
                    code = exc.code
                else:
                    if sys.stderr is not None:
                        sys.stderr.write(f"{exc.code}\n")
                    code = 1
        return code, captured[0], captured[1]


def spawn_cli_in_process(
    argv: Sequence[str],
    *,
    stdin: Any = None,
    stdout: Any = None,
    stderr: Any = None,
    env: Mapping[str, str] | None = None,
    cwd: str | os.PathLike[str] | None = None,
    text: bool = False,
    fail: Sequence[str] = (),
    noop: bool = False,
    command: list[str] | None = None,
) -> _CompletedProcess:
    """Execute ``wgsextract_cli.main.main`` in-process as a Popen-compatible handle."""
    cmd = (
        list(command)
        if command is not None
        else [sys.executable, "-m", "wgsextract_cli.main", *argv]
    )
    joined = " ".join(argv)
    code: int | None = None
    stdout_text = ""
    stderr_text = ""
    for broken in fail:
        if f" {broken} " in f"{joined} ":
            code = 1
            stderr_text = f"{broken} went wrong\n"
            break
    if code is None:
        if noop:
            code = 0
        else:
            code, stdout_text, stderr_text = run_cli_in_process(
                argv,
                env=env,
                cwd=cwd,
                stdin_str="" if stdin == subprocess.DEVNULL else None,
            )

    stderr_target = stderr
    if stderr_target == subprocess.STDOUT:
        stdout_text += stderr_text
        stderr_text = ""
        stderr_target = None
    out_stream, out_data = _deliver_stream(
        stdout, stdout_text, text=text, fallback_stream=sys.stdout
    )
    err_stream, err_data = _deliver_stream(
        stderr_target, stderr_text, text=text, fallback_stream=sys.stderr
    )
    return _CompletedProcess(
        cmd,
        code,
        out_stream,
        err_stream,
        stdout_data=out_data,
        stderr_data=err_data,
    )


def _empty_completed(
    command: list[str],
    *,
    stdout: Any,
    stderr: Any,
    text: bool,
) -> _CompletedProcess:
    empty: str | bytes = "" if text else b""
    stdout_obj: Any = (
        (io.StringIO("") if text else io.BytesIO(b""))
        if stdout == subprocess.PIPE
        else None
    )
    stderr_obj: Any = (
        (io.StringIO("") if text else io.BytesIO(b""))
        if stderr == subprocess.PIPE
        else None
    )
    return _CompletedProcess(
        command,
        0,
        stdout_obj,
        stderr_obj,
        stdout_data=empty if stdout == subprocess.PIPE else None,
        stderr_data=empty if stderr == subprocess.PIPE else None,
    )


def _try_cached_bwa_index(
    command: list[str],
    real_bwa: str,
    *,
    cwd: str | os.PathLike[str] | None,
    env: Mapping[str, str] | None,
    stdout: Any,
    stderr: Any,
    text: bool,
) -> _CompletedProcess | None:
    """Serve ``bwa index [-p PREFIX] FASTA`` from the atomic ``prepared_files`` cache."""
    if not cacheable_tool(real_bwa):
        return None
    if len(command) < 3 or command[1] != "index":
        return None
    args = command[2:]
    prefix: str | None = None
    fasta_arg: str | None = None
    i = 0
    while i < len(args):
        if args[i] == "-p" and i + 1 < len(args):
            prefix = args[i + 1]
            i += 2
        elif args[i].startswith("-"):
            return None
        else:
            if fasta_arg is not None:
                return None
            fasta_arg = args[i]
            i += 1
    if fasta_arg is None:
        return None
    base_dir = Path(cwd) if cwd is not None else Path.cwd()
    fasta = (base_dir / fasta_arg) if not os.path.isabs(fasta_arg) else Path(fasta_arg)
    if not fasta.is_file():
        return None
    target_prefix = (
        (base_dir / prefix)
        if prefix and not os.path.isabs(prefix)
        else Path(prefix)
        if prefix
        else fasta
    )
    fasta_bytes = fasta.read_bytes()
    content = (
        b"bwa-index\0" + _HELPER_IDENTITY + b"\0" + hashlib.sha256(fasta_bytes).digest()
    )
    resolved_bwa = str(Path(real_bwa).resolve())

    def build(root: Path) -> None:
        staged = root / "ref.fa"
        staged.write_bytes(fasta_bytes)
        subprocess.run(
            [resolved_bwa, "index", "-p", str(staged), str(staged)],
            check=True,
            capture_output=True,
            env=dict(env) if env is not None else None,
        )

    names = tuple("ref.fa" + suffix for suffix in _BWA_INDEX_SUFFIXES)
    prepared = prepared_files(content, resolved_bwa, names, build)
    for name, suffix in zip(names, _BWA_INDEX_SUFFIXES, strict=True):
        copy_prepared(prepared / name, Path(f"{target_prefix}{suffix}"))
    return _empty_completed(command, stdout=stdout, stderr=stderr, text=text)


def _try_cached_minimap2_index(
    command: list[str],
    real_minimap2: str,
    *,
    cwd: str | os.PathLike[str] | None,
    env: Mapping[str, str] | None,
    stdout: Any,
    stderr: Any,
    text: bool,
) -> _CompletedProcess | None:
    """Serve ``minimap2 [flags...] -d OUT FASTA`` from the atomic ``prepared_files`` cache."""
    if not cacheable_tool(real_minimap2):
        return None
    args = command[1:]
    if "-d" not in args:
        return None
    d_idx = args.index("-d")
    if d_idx + 2 != len(args) - 1:
        return None
    out_arg, fasta_arg = args[d_idx + 1], args[d_idx + 2]
    prefix_flags = args[:d_idx]
    # Threads do not alter minimap2's .mmi index content; strip -t N from cache key.
    key_flags: list[str] = []
    i = 0
    while i < len(prefix_flags):
        if prefix_flags[i] == "-t" and i + 1 < len(prefix_flags):
            i += 2
            continue
        key_flags.append(prefix_flags[i])
        i += 1
    base_dir = Path(cwd) if cwd is not None else Path.cwd()
    fasta = (base_dir / fasta_arg) if not os.path.isabs(fasta_arg) else Path(fasta_arg)
    out_path = (base_dir / out_arg) if not os.path.isabs(out_arg) else Path(out_arg)
    if not fasta.is_file():
        return None
    fasta_bytes = fasta.read_bytes()
    content = (
        b"minimap2-index\0"
        + _HELPER_IDENTITY
        + b"\0"
        + repr(key_flags).encode("utf-8")
        + b"\0"
        + hashlib.sha256(fasta_bytes).digest()
    )
    resolved_mm2 = str(Path(real_minimap2).resolve())

    def build(root: Path) -> None:
        staged_fa = root / "ref.fa"
        staged_fa.write_bytes(fasta_bytes)
        subprocess.run(
            [resolved_mm2, *prefix_flags, "-d", str(root / "ref.mmi"), str(staged_fa)],
            check=True,
            capture_output=True,
            env=dict(env) if env is not None else None,
        )

    prepared = prepared_files(content, resolved_mm2, ("ref.mmi",), build)
    copy_prepared(prepared / "ref.mmi", out_path)
    return _empty_completed(command, stdout=stdout, stderr=stderr, text=text)


def _try_in_process_chunk_groups(
    command: list[str],
    *,
    stdin: Any,
    stderr: Any,
    env: Mapping[str, str] | None,
    cwd: str | os.PathLike[str] | None,
) -> Any | None:
    """Run ``python -m wgsextract_cli.core.alignment._chunk_groups`` on a worker thread.

    Duplicates ``stdin``'s OS file descriptor before returning so the caller
    (``run_pipeline``) can safely close the upstream pipe handle immediately.
    Falls back to a real subprocess if ``stdin`` has no real file descriptor or
    ``cwd`` differs from the current working directory.
    """
    if (
        len(command) != 9
        or command[1:3] != ["-m", "wgsextract_cli.core.alignment._chunk_groups"]
        or not _matches_executable(command[0], _REAL_PYTHON, env)
    ):
        return None
    if cwd is not None and Path(cwd).resolve() != Path.cwd().resolve():
        return None
    if stdin is None or isinstance(stdin, int):
        return None
    fileno = getattr(stdin, "fileno", None)
    if not callable(fileno):
        return None
    try:
        duped_fd = os.dup(int(fileno()))
    except (OSError, ValueError, io.UnsupportedOperation):
        return None

    manifest = Path(command[3])
    reference = command[4]
    fmt = command[5]
    try:
        format_options = json.loads(command[6])
        threads = int(command[7])
        number = int(command[8])
    except (ValueError, TypeError):
        os.close(duped_fd)
        return None

    err_fd: int | None = None
    if stderr is not None and not isinstance(stderr, int):
        err_fileno = getattr(stderr, "fileno", None)
        if callable(err_fileno):
            with suppress(OSError, ValueError, io.UnsupportedOperation):
                err_fd = os.dup(int(err_fileno()))

    return _ChunkGroupsThreadProcess(
        command,
        duped_fd,
        err_fd,
        manifest,
        number,
        reference,
        fmt,
        format_options,
        threads,
    )


class _ChunkGroupsThreadProcess:
    """Popen-compatible handle running ``split_groups`` in a background thread."""

    def __init__(
        self,
        args: list[str],
        in_fd: int,
        err_fd: int | None,
        manifest: Path,
        number: int,
        reference: str,
        fmt: str,
        format_options: list[str],
        threads: int,
    ) -> None:
        self.args = args
        # Non-existent positive 32-bit PID: psutil.Process raises NoSuchProcess
        # (not ValueError) and os.getpgid raises ProcessLookupError (never pgid 0).
        self.pid = 0x7FFFFFFF
        self.returncode: int | None = None
        self.stdin: Any = None
        self.stdout: Any = None
        self.stderr: Any = None
        self._done = threading.Event()
        self._cancel = threading.Event()
        self._terminated_code: int | None = None
        self._in_fd: int | None = in_fd
        self._err_fd: int | None = err_fd
        self._lock = threading.Lock()
        self._thread = threading.Thread(
            target=self._run,
            args=(manifest, number, reference, fmt, format_options, threads),
            name=f"in-process-chunk-groups-{number}",
            daemon=True,
        )
        self._thread.start()

    def _run(
        self,
        manifest: Path,
        number: int,
        reference: str,
        fmt: str,
        format_options: list[str],
        threads: int,
    ) -> None:
        from wgsextract_cli.core.alignment._chunk_groups import (
            SplitCancelled,
            split_groups,
        )

        code = 0
        err_text = ""
        in_fd = self._in_fd
        self._in_fd = None
        try:
            assert in_fd is not None
            with os.fdopen(in_fd, "rb") as stream:
                split_groups(
                    manifest,
                    number,
                    reference,
                    fmt,
                    format_options,
                    threads,
                    source_stream=stream,
                    cancel_event=self._cancel,
                )
        except SplitCancelled:
            code = -signal.SIGTERM
        except BaseException:
            if not self._cancel.is_set():
                code = 1
                err_text = traceback.format_exc()
        finally:
            if err_text and self._err_fd is not None:
                with suppress(OSError):
                    os.write(self._err_fd, err_text.encode("utf-8", errors="replace"))
            if self._err_fd is not None:
                fd = self._err_fd
                self._err_fd = None
                with suppress(OSError):
                    os.close(fd)
            with self._lock:
                if self.returncode is None:
                    if self._cancel.is_set() and self._terminated_code is not None:
                        self.returncode = self._terminated_code
                    else:
                        self.returncode = code
            self._done.set()

    def poll(self) -> int | None:
        return self.returncode

    def _internal_poll(self, *_args: Any, **_kwargs: Any) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if not self._done.wait(timeout=timeout):
            raise subprocess.TimeoutExpired(self.args, timeout or 0.0)
        self._thread.join()
        assert self.returncode is not None
        return self.returncode

    def communicate(
        self, input: Any = None, timeout: float | None = None
    ) -> tuple[Any, Any]:
        del input
        self.wait(timeout=timeout)
        return None, None

    def terminate(self) -> None:
        with self._lock:
            if self.returncode is None and self._terminated_code is None:
                self._terminated_code = -signal.SIGTERM
        self._cancel.set()

    def kill(self) -> None:
        sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
        with self._lock:
            if self.returncode is None:
                self._terminated_code = -sigkill
        self._cancel.set()


def install_spawn_hooks(
    monkeypatch: pytest.MonkeyPatch,
    *,
    in_process_cli: bool = False,
    in_process_chunk_groups: bool = False,
    fail: Sequence[str] = (),
    noop: bool = False,
    cache_bwa_index: bool = False,
    cache_minimap2_index: bool = False,
    on_spawn: Callable[[list[str]], None] | None = None,
) -> None:
    """Install exact-path ``ProcessRegistry.spawn`` hooks for the active test or fixture."""
    prev_spawn = process_registry.ProcessRegistry.spawn
    real_bwa = shutil.which("bwa") if cache_bwa_index else None
    real_mm2 = shutil.which("minimap2") if cache_minimap2_index else None

    def hooked_spawn(
        self: process_registry.ProcessRegistry,
        key: str,
        command: Sequence[str],
        **kwargs: Any,
    ) -> Any:
        cmd = [os.fspath(part) for part in command]
        if on_spawn is not None:
            on_spawn(cmd)
        env: Mapping[str, str] | None = kwargs.get("env")
        cwd: str | os.PathLike[str] | None = kwargs.get("cwd")
        stdin = kwargs.get("stdin")
        text = bool(kwargs.get("text") or kwargs.get("encoding"))

        if (
            in_process_cli
            and threading.current_thread() is threading.main_thread()
            and stdin in (None, subprocess.DEVNULL)
            and _is_wgsextract_cli_command(cmd)
        ):
            return spawn_cli_in_process(
                cmd[3:],
                stdin=stdin,
                stdout=kwargs.get("stdout"),
                stderr=kwargs.get("stderr"),
                env=env,
                cwd=cwd,
                text=text,
                fail=fail,
                noop=noop,
                command=cmd,
            )

        if in_process_chunk_groups:
            thread_proc = _try_in_process_chunk_groups(
                cmd,
                stdin=stdin,
                stderr=kwargs.get("stderr"),
                env=env,
                cwd=cwd,
            )
            if thread_proc is not None:
                return thread_proc

        if real_bwa is not None and cmd and _matches_executable(cmd[0], real_bwa, env):
            cached = _try_cached_bwa_index(
                cmd,
                real_bwa,
                cwd=cwd,
                env=env,
                stdout=kwargs.get("stdout"),
                stderr=kwargs.get("stderr"),
                text=text,
            )
            if cached is not None:
                return cached

        if real_mm2 is not None and cmd and _matches_executable(cmd[0], real_mm2, env):
            cached = _try_cached_minimap2_index(
                cmd,
                real_mm2,
                cwd=cwd,
                env=env,
                stdout=kwargs.get("stdout"),
                stderr=kwargs.get("stderr"),
                text=text,
            )
            if cached is not None:
                return cached

        return prev_spawn(self, key, command, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", hooked_spawn)


def install_in_process_cli_children(monkeypatch: pytest.MonkeyPatch) -> None:
    """Intercept child ``[sys.executable, '-m', 'wgsextract_cli...']`` launches
    at ``ProcessRegistry.spawn`` and run them in-process on the main thread.
    """
    install_spawn_hooks(monkeypatch, in_process_cli=True)


@pytest.fixture
def in_process_cli_children(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run child ``wgsextract_cli`` CLI subcommands in-process."""
    install_in_process_cli_children(monkeypatch)


@contextmanager
def spawn_hooks_context(
    *,
    in_process_cli: bool = False,
    in_process_chunk_groups: bool = False,
    fail: Sequence[str] = (),
    noop: bool = False,
    cache_bwa_index: bool = False,
    cache_minimap2_index: bool = False,
    on_spawn: Callable[[list[str]], None] | None = None,
) -> Any:
    """Context-manager form for module-scoped fixtures."""
    with pytest.MonkeyPatch.context() as mp:
        install_spawn_hooks(
            mp,
            in_process_cli=in_process_cli,
            in_process_chunk_groups=in_process_chunk_groups,
            fail=fail,
            noop=noop,
            cache_bwa_index=cache_bwa_index,
            cache_minimap2_index=cache_minimap2_index,
            on_spawn=on_spawn,
        )
        yield

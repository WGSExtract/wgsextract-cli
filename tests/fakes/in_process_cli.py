"""In-process execution for CLI child invocations and atomic aligner-index caches.

Intercepts only exact-path invocations at ``ProcessRegistry.spawn`` so every
production ``benchmark`` / ``run_command`` / ``ChunkedAlignment`` code path
runs unchanged while avoiding redundant Python startups and repeated identical
``bwa index`` / ``minimap2 -d`` builds across tests.
"""

from __future__ import annotations

import contextvars
import copy
import io
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import Any

import pytest

from tests.fakes._subprocess_shim import (
    _CompletedProcess as _CompletedProcess,
)
from tests.fakes._subprocess_shim import (
    _deliver_stream as _deliver_stream,
)
from tests.fakes._subprocess_shim import (
    _file_object_fd as _file_object_fd,
)
from tests.fakes._subprocess_shim import (
    _is_regular_file_fd as _is_regular_file_fd,
)
from tests.fakes._subprocess_shim import (
    _start_fd_drain as _start_fd_drain,
)
from tests.fakes._subprocess_shim import (
    _write_all_fd as _write_all_fd,
)
from tests.fakes.spawn_hooks import (
    _BWA_INDEX_SUFFIXES as _BWA_INDEX_SUFFIXES,
)
from tests.fakes.spawn_hooks import (
    _HELPER_IDENTITY as _HELPER_IDENTITY,
)
from tests.fakes.spawn_hooks import (
    _REAL_PYTHON as _REAL_PYTHON,
)
from tests.fakes.spawn_hooks import (
    _ChunkGroupsThreadProcess as _ChunkGroupsThreadProcess,
)
from tests.fakes.spawn_hooks import (
    _empty_completed as _empty_completed,
)
from tests.fakes.spawn_hooks import (
    _matches_executable as _matches_executable,
)
from tests.fakes.spawn_hooks import (
    _resolve_executable as _resolve_executable,
)
from tests.fakes.spawn_hooks import (
    _try_cached_bwa_index as _try_cached_bwa_index,
)
from tests.fakes.spawn_hooks import (
    _try_cached_minimap2_index as _try_cached_minimap2_index,
)
from tests.fakes.spawn_hooks import (
    _try_in_process_chunk_groups as _try_in_process_chunk_groups,
)
from wgsextract_cli.core import config, execution_context, process_registry, stop
from wgsextract_cli.core._context_state import ConfigState
from wgsextract_cli.core.workspace_activity import WORKSPACE_LEASE_ARGUMENT

_REAL_PYTHON_PATH = Path(sys.executable).resolve()
_CLI_MODULES = frozenset({"wgsextract_cli", "wgsextract_cli.main"})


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

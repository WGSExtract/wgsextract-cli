"""In-process execution for CLI child invocations and atomic aligner-index caches.

Intercepts only exact-path invocations at ``ProcessRegistry.spawn`` so every
production ``benchmark`` / ``run_command`` / ``ChunkedAlignment`` code path
runs unchanged while avoiding redundant Python startups and repeated identical
``bwa index`` / ``minimap2 -d`` builds across tests.
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import IO, Any, cast

import pytest

from tests.prepared_data import cacheable_tool, copy_prepared, prepared_files
from wgsextract_cli.core import config, execution_context, process_registry, stop
from wgsextract_cli.core._context_state import ConfigState
from wgsextract_cli.core.alignment import bwa_index
from wgsextract_cli.core.workspace_activity import WORKSPACE_LEASE_ARGUMENT

_REAL_SPAWN = process_registry.ProcessRegistry.spawn
_REAL_PYTHON = os.path.normcase(os.path.abspath(sys.executable))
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


class _NonClosingBinaryIO(io.RawIOBase):
    """Wrap a binary stream so detaching a TextIOWrapper never closes it."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream

    def readable(self) -> bool:
        return bool(getattr(self._stream, "readable", lambda: False)())

    def writable(self) -> bool:
        return bool(getattr(self._stream, "writable", lambda: False)())

    def seekable(self) -> bool:
        return bool(getattr(self._stream, "seekable", lambda: False)())

    def read(self, size: int = -1) -> bytes:
        data = self._stream.read(size)
        return bytes(data) if data is not None else b""

    def readinto(self, b: Any) -> int:
        data = self._stream.read(len(b))
        if not data:
            return 0
        b[: len(data)] = data
        return len(data)

    def write(self, b: Any) -> int:
        written = self._stream.write(b)
        return len(b) if written is None else int(written)

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        return int(self._stream.seek(offset, whence))

    def tell(self) -> int:
        return int(self._stream.tell())

    def flush(self) -> None:
        self._stream.flush()

    def close(self) -> None:
        with suppress(Exception):
            self._stream.flush()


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


def _text_stream(
    target: Any, *, mode: str, stack: ExitStack
) -> tuple[Any, io.StringIO | None]:
    """Return a text stream for ``sys.stdin``/``stdout``/``stderr`` without closing ``target``."""
    if target is None:
        return (
            sys.stdin if mode == "r" else sys.stdout if mode == "w" else sys.stderr
        ), None
    if target == subprocess.DEVNULL:
        buf = io.StringIO()
        return buf, None
    if target == subprocess.PIPE:
        buf = io.StringIO()
        return buf, buf
    if isinstance(target, io.TextIOBase):
        return target, None
    wrapper = io.TextIOWrapper(
        cast(IO[bytes], _NonClosingBinaryIO(target)),
        encoding="utf-8",
        errors="replace",
        newline="\n" if mode != "r" else None,
    )

    def _release() -> None:
        with suppress(Exception):
            wrapper.flush()
        with suppress(Exception):
            wrapper.detach()

    stack.callback(_release)
    return wrapper, None


def _strip_parent_pid(argv: list[str]) -> tuple[list[str], str | None]:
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


def run_cli_in_process(
    argv: list[str],
    *,
    stdin: Any = None,
    stdout: Any = None,
    stderr: Any = None,
    env: Mapping[str, str] | None = None,
    cwd: str | os.PathLike[str] | None = None,
    text: bool = False,
    fail: Sequence[str] = (),
    noop: bool = False,
) -> _CompletedProcess:
    """Execute ``wgsextract_cli.main.main`` synchronously in this process."""
    from wgsextract_cli.main import main as cli_main

    command = [sys.executable, "-m", "wgsextract_cli.main", *argv]
    with ExitStack() as stack:
        stdin_stream, _ = _text_stream(stdin, mode="r", stack=stack)
        stdout_stream, stdout_pipe = _text_stream(stdout, mode="w", stack=stack)
        stderr_stream, stderr_pipe = _text_stream(stderr, mode="e", stack=stack)

        joined = " ".join(argv)
        for broken in fail:
            if f" {broken} " in f"{joined} ":
                stderr_stream.write(f"{broken} went wrong\n")
                stderr_stream.flush()
                return _build_completed(command, 1, stdout_pipe, stderr_pipe, text=text)
        if noop:
            return _build_completed(command, 0, stdout_pipe, stderr_pipe, text=text)

        cleaned_argv, admitted_by = _strip_parent_pid(argv)

        # Save and restore process-global state touched by CLI entry point.
        with config._load_lock:
            saved_process_config = (
                config._PROCESS_CONFIG.path,
                dict(config._PROCESS_CONFIG.values),
                config._PROCESS_CONFIG.loaded,
            )
        saved_stdin, saved_stdout, saved_stderr = sys.stdin, sys.stdout, sys.stderr
        saved_signals: dict[signal.Signals, Any] = {
            sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)
        }
        saved_stop_state = (stop.signum, stop._delivered, stop._installed)
        root_logger = logging.getLogger()
        saved_handlers = list(root_logger.handlers)
        saved_level = root_logger.level
        saved_cwd = os.getcwd() if cwd is not None else None
        saved_env = os.environ.copy() if env is not None else None

        def _restore() -> None:
            with suppress(Exception):
                stdout_stream.flush()
            with suppress(Exception):
                stderr_stream.flush()
            sys.stdin, sys.stdout, sys.stderr = saved_stdin, saved_stdout, saved_stderr
            for handler in list(root_logger.handlers):
                if handler not in saved_handlers:
                    root_logger.removeHandler(handler)
                    with suppress(Exception):
                        handler.close()
            root_logger.handlers[:] = saved_handlers
            root_logger.setLevel(saved_level)
            stop.signum, stop._delivered, stop._installed = saved_stop_state
            for sig, handler in saved_signals.items():
                signal.signal(sig, handler)
            if saved_cwd is not None:
                os.chdir(saved_cwd)
            if saved_env is not None:
                os.environ.clear()
                os.environ.update(saved_env)
            with config._load_lock:
                config._PROCESS_CONFIG.path = saved_process_config[0]
                config._PROCESS_CONFIG.values.clear()
                config._PROCESS_CONFIG.values.update(saved_process_config[1])
                config._PROCESS_CONFIG.loaded = saved_process_config[2]

        stack.callback(_restore)

        if env is not None:
            os.environ.clear()
            os.environ.update(env)
        if cwd is not None:
            os.chdir(cwd)
        sys.stdin = stdin_stream
        sys.stdout = stdout_stream
        sys.stderr = stderr_stream
        root_logger.handlers.clear()
        stop.reset()

        returncode = 0
        # Fresh ExecutionContext and isolated ConfigState (like a real subprocess),
        # while keeping other ContextVars (e.g. packaged_templates).
        with execution_context.bound(
            result=None,
            json_mode=False,
            progress=None,
            cancel=None,
            child_stdout_to_stderr=False,
            tool_hook=None,
            config=ConfigState(),
            process_scope=None,
            allow_downloads=None,
            network_mode=None,
            allow_large_download=False,
            public_http_origins=None,
            result_card=None,
            compression_threads=None,
            server_job=False,
            approved_online_only=frozenset(),
            conversion_evidence=None,
        ):
            try:
                cli_main(cleaned_argv, admitted_by=admitted_by)
            except SystemExit as exc:
                if exc.code is None:
                    returncode = 0
                elif isinstance(exc.code, int):
                    returncode = exc.code
                else:
                    stderr_stream.write(f"{exc.code}\n")
                    returncode = 1
        return _build_completed(
            command, returncode, stdout_pipe, stderr_pipe, text=text
        )


def _build_completed(
    command: list[str],
    returncode: int,
    stdout_pipe: io.StringIO | None,
    stderr_pipe: io.StringIO | None,
    *,
    text: bool,
) -> _CompletedProcess:
    stdout_text = stdout_pipe.getvalue() if stdout_pipe is not None else None
    stderr_text = stderr_pipe.getvalue() if stderr_pipe is not None else None
    stdout_data: str | bytes | None = None
    stderr_data: str | bytes | None = None
    stdout_obj: Any = None
    stderr_obj: Any = None
    if stdout_text is not None:
        stdout_data = stdout_text if text else stdout_text.encode("utf-8")
        stdout_obj = (
            io.StringIO(stdout_text)
            if text
            else io.BytesIO(stdout_text.encode("utf-8"))
        )
    if stderr_text is not None:
        stderr_data = stderr_text if text else stderr_text.encode("utf-8")
        stderr_obj = (
            io.StringIO(stderr_text)
            if text
            else io.BytesIO(stderr_text.encode("utf-8"))
        )
    return _CompletedProcess(
        command,
        returncode,
        stdout_obj,
        stderr_obj,
        stdout_data=stdout_data,
        stderr_data=stderr_data,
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


def install_spawn_hooks(
    monkeypatch: pytest.MonkeyPatch,
    *,
    in_process_cli: bool = False,
    fail: Sequence[str] = (),
    noop: bool = False,
    cache_bwa_index: bool = False,
    cache_minimap2_index: bool = False,
    on_spawn: Callable[[list[str]], None] | None = None,
) -> None:
    """Install exact-path ``ProcessRegistry.spawn`` hooks for the active test or fixture."""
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
        text = bool(kwargs.get("text") or kwargs.get("encoding"))

        if (
            in_process_cli
            and len(cmd) >= 3
            and cmd[1:3] == ["-m", "wgsextract_cli.main"]
            and _matches_executable(cmd[0], _REAL_PYTHON, env)
        ):
            return run_cli_in_process(
                cmd[3:],
                stdin=kwargs.get("stdin"),
                stdout=kwargs.get("stdout"),
                stderr=kwargs.get("stderr"),
                env=env,
                cwd=cwd,
                text=text,
                fail=fail,
                noop=noop,
            )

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

        return _REAL_SPAWN(self, key, command, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", hooked_spawn)


@contextmanager
def spawn_hooks_context(
    *,
    in_process_cli: bool = False,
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
            fail=fail,
            noop=noop,
            cache_bwa_index=cache_bwa_index,
            cache_minimap2_index=cache_minimap2_index,
            on_spawn=on_spawn,
        )
        yield

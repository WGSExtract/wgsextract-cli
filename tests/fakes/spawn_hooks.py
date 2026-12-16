"""Pure non-CLI ``ProcessRegistry.spawn`` hooks: aligner index caches and chunk-group threads."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import traceback
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

import pytest

from tests.fakes._subprocess_shim import _CompletedProcess
from tests.prepared_data import cacheable_tool, copy_prepared, prepared_files
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.alignment import bwa_index

_REAL_PYTHON = os.path.normcase(os.path.abspath(sys.executable))
_HELPER_IDENTITY = Path(__file__).read_bytes()
_BWA_INDEX_SUFFIXES = bwa_index.INDEX_SUFFIXES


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


def install_tool_spawn_hooks(
    monkeypatch: pytest.MonkeyPatch,
    *,
    in_process_chunk_groups: bool = False,
    cache_bwa_index: bool = False,
    cache_minimap2_index: bool = False,
    on_spawn: Callable[[list[str]], None] | None = None,
) -> None:
    """Install non-CLI ``ProcessRegistry.spawn`` hooks (index caches / chunk-group threads)."""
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


@contextmanager
def tool_spawn_hooks_context(
    *,
    in_process_chunk_groups: bool = False,
    cache_bwa_index: bool = False,
    cache_minimap2_index: bool = False,
    on_spawn: Callable[[list[str]], None] | None = None,
) -> Any:
    """Context-manager form of ``install_tool_spawn_hooks`` for module-scoped fixtures."""
    with pytest.MonkeyPatch.context() as mp:
        install_tool_spawn_hooks(
            mp,
            in_process_chunk_groups=in_process_chunk_groups,
            cache_bwa_index=cache_bwa_index,
            cache_minimap2_index=cache_minimap2_index,
            on_spawn=on_spawn,
        )
        yield

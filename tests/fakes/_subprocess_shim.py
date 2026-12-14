"""Minimal Popen-compatible shim and stream delivery for test fakes."""

from __future__ import annotations

import io
import os
import stat
import subprocess
from contextlib import suppress
from typing import Any

from wgsextract_cli.core import execution_context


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

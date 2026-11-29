"""Keep a CLI pipe drainer responsive without polling for every record."""

import io
import os
import queue
import select
import selectors
import sys
from collections.abc import Callable
from concurrent.futures import Future
from typing import IO, Any, TypeVar

from wgsextract_cli.core import stop
from wgsextract_cli.core.execution_context import context_thread

_T = TypeVar("_T")


class _InterruptibleRaw(io.RawIOBase):
    def __init__(self, raw: io.RawIOBase, unblock: Callable[[], None]) -> None:
        self._raw = raw
        self._unblock = unblock
        self._requests: queue.SimpleQueue[Callable[[], None] | None] | None = None

    def fileno(self) -> int:
        return self._raw.fileno()

    def readable(self) -> bool:
        return self._raw.readable()

    def writable(self) -> bool:
        return self._raw.writable()

    def close(self) -> None:
        if self._requests is not None:
            self._requests.put(None)
        try:
            self._raw.close()
        finally:
            super().close()

    def _windows_call(self, operation: Callable[[], _T]) -> _T:
        if self._requests is None:
            requests: queue.SimpleQueue[Callable[[], None] | None] = queue.SimpleQueue()
            self._requests = requests

            def work() -> None:
                while (request := requests.get()) is not None:
                    request()

            context_thread(work, daemon=True).start()

        result: Future[_T] = Future()

        def perform() -> None:
            try:
                result.set_result(operation())
            except BaseException as error:
                result.set_exception(error)

        self._requests.put(perform)
        return stop.wait_for_result(result, unblock=self._unblock)

    def readinto(self, buffer: Any) -> int | None:
        if not stop.checkpoints_enabled():
            return self._raw.readinto(buffer)
        if sys.platform == "win32":
            size = len(buffer)
            data = self._windows_call(lambda: self._raw.read(size))
            if data is None:
                return None
            buffer[: len(data)] = data
            return len(data)
        self._wait_posix(selectors.EVENT_READ)
        return self._raw.readinto(buffer)

    def write(self, buffer: Any) -> int | None:
        if not stop.checkpoints_enabled():
            return self._raw.write(buffer)
        if sys.platform == "win32":
            data = bytes(buffer)
            return self._windows_call(lambda: self._raw.write(data))
        self._wait_posix(selectors.EVENT_WRITE)
        # A blocking pipe can write PIPE_BUF bytes once writable.
        return self._raw.write(buffer[: select.PIPE_BUF])

    def _wait_posix(self, event: int) -> None:
        if sys.platform == "win32":
            raise AssertionError("Windows pipe I/O uses a worker")
        try:
            with selectors.PollSelector() as selector:
                selector.register(self.fileno(), event)
                while True:
                    stop.checkpoint()
                    if selector.select(0.1):
                        stop.checkpoint()
                        return
        except KeyboardInterrupt:
            self._unblock()
            raise


def interruptible_pipe(
    stream: IO[Any] | None, unblock: Callable[[], None]
) -> IO[Any] | None:
    if stream is None:
        return None
    text = stream if isinstance(stream, io.TextIOWrapper) else None
    binary = text.detach() if text else stream
    assert isinstance(binary, io.BufferedIOBase)
    raw = binary.detach()
    pipe = _InterruptibleRaw(raw, unblock)
    buffered: io.BufferedIOBase
    if pipe.readable():
        buffered = io.BufferedReader(pipe, buffer_size=64 * 1024)
    else:
        buffered = io.BufferedWriter(pipe, buffer_size=64 * 1024)
    if text is not None:
        return io.TextIOWrapper(
            buffered,
            encoding=text.encoding,
            errors=text.errors,
            line_buffering=text.line_buffering,
            write_through=text.write_through,
        )
    return buffered


def prompt(message: str) -> str:
    with Prompt() as ask:
        return ask(message)


class Prompt:
    """Keep a single text decoder and input buffer across related prompts."""

    def __init__(self) -> None:
        self._stream: io.TextIOWrapper | None = None

    def __enter__(self) -> "Prompt":
        if stop.checkpoints_enabled():
            try:
                # On Windows open() recognizes console descriptors and reads
                # their UTF-8 transcoding, just like standard input.
                binary = open(os.dup(sys.stdin.fileno()), "rb")  # noqa: SIM115
            except (OSError, ValueError):
                return self
            stream = binary
            if sys.platform != "win32":
                stream = io.BufferedReader(
                    _InterruptibleRaw(binary.detach(), lambda: None)
                )
            self._stream = io.TextIOWrapper(
                stream, encoding=sys.stdin.encoding, errors=sys.stdin.errors
            )
        return self

    def __exit__(self, *_: object) -> None:
        # A Windows reader can still be blocked after cancellation. Let that
        # reader release its private stream when the read eventually returns.
        if self._stream is not None and not (
            sys.platform == "win32" and stop.requested()
        ):
            self._stream.close()
        self._stream = None

    def __call__(self, message: str) -> str:
        if self._stream is None:
            return input(message)
        print(message, end="", flush=True)
        read = self._stream.readline
        line = stop.wait_for_io(read) if sys.platform == "win32" else read()
        stop.checkpoint()
        if not line:
            raise EOFError
        return line.removesuffix("\n")

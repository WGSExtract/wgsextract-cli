"""Drain tool diagnostics while a caller streams its standard output."""

from __future__ import annotations

import subprocess
from collections import deque
from collections.abc import Sequence
from typing import IO, Any

from .execution_context import context_thread
from .utils import popen


class StderrTail:
    def __init__(self, process: subprocess.Popen[str]) -> None:
        self.lines: deque[str] = deque(maxlen=20)
        self._thread = context_thread(
            target=self._drain, args=(process.stderr,), daemon=True
        )
        self._thread.start()

    def _drain(self, stream: IO[str] | None) -> None:
        if stream is not None:
            with stream:
                for line in stream:
                    self.lines.append(line.rstrip())

    def join(self) -> None:
        # A wrapper's descendants can keep the stderr pipe open after it exits.
        self._thread.join(timeout=5)

    def tail(self) -> str:
        self.join()
        return "\n".join(self.lines)


def start_with_stderr_tail(
    command: Sequence[str], **kwargs: Any
) -> tuple[subprocess.Popen[str], StderrTail]:
    process = popen(command, stderr=subprocess.PIPE, text=True, **kwargs)
    try:
        return process, StderrTail(process)
    except BaseException:
        with process:
            process.kill()
        raise

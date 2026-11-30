"""Subprocess pipe and wait checkpoints for the synchronous CLI."""

import subprocess
import threading
import time
import weakref
from collections.abc import Sequence
from typing import Any

from wgsextract_cli.core import stop
from wgsextract_cli.core._interruptible_pipe import interruptible_pipe
from wgsextract_cli.core.process_registry import terminate_trees


class ManagedPopen(subprocess.Popen[Any]):
    relays: Sequence[threading.Thread] = ()  # noqa: TID251 -- an annotation

    def make_pipes_interruptible(self) -> None:
        process = weakref.ref(self)

        def cancel() -> None:
            if proc := process():
                terminate_trees([proc])

        self.stdin = interruptible_pipe(self.stdin, cancel)
        self.stdout = interruptible_pipe(self.stdout, cancel)
        self.stderr = interruptible_pipe(self.stderr, cancel)

    def poll(self) -> int | None:
        returncode = super().poll()
        if returncode is None or any(relay.is_alive() for relay in self.relays):
            return None
        return returncode

    def wait(self, timeout: float | None = None) -> int:
        deadline = None if timeout is None else time.monotonic() + timeout
        try:
            while stop.checkpoints_enabled():
                remaining = (
                    0.1 if deadline is None else max(0.0, deadline - time.monotonic())
                )
                stop.checkpoint()
                try:
                    return self._wait_and_drain(min(remaining, 0.1))
                except subprocess.TimeoutExpired as error:
                    if deadline is not None and time.monotonic() >= deadline:
                        assert timeout is not None
                        error.timeout = timeout
                        raise
            return self._wait_and_drain(timeout)
        except KeyboardInterrupt:
            if stop.requested():
                terminate_trees([self])
            raise

    def _wait_and_drain(self, timeout: float | None) -> int:
        deadline = None if timeout is None else time.monotonic() + timeout
        code = super().wait(timeout)
        for relay in self.relays:
            while relay.is_alive():
                if deadline is None:
                    relay.join(timeout=0.1)
                else:
                    relay.join(max(0.0, deadline - time.monotonic()))
                    if relay.is_alive():
                        raise subprocess.TimeoutExpired(self.args, timeout or 0)
        return code

    def communicate(
        self, input: Any = None, timeout: float | None = None
    ) -> tuple[Any, Any]:
        deadline = None if timeout is None else time.monotonic() + timeout
        try:
            while stop.checkpoints_enabled():
                stop.checkpoint()
                remaining = (
                    0.1 if deadline is None else max(0.0, deadline - time.monotonic())
                )
                try:
                    return super().communicate(input=input, timeout=min(remaining, 0.1))
                except subprocess.TimeoutExpired as error:
                    if deadline is not None and time.monotonic() >= deadline:
                        assert timeout is not None
                        error.timeout = timeout
                        raise
                    input = None  # Popen retains pending input after a timed wait.
            return super().communicate(input=input, timeout=timeout)
        except KeyboardInterrupt:
            if stop.requested():
                terminate_trees([self])
            raise

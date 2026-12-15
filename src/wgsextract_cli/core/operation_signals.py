"""Progress and cooperative cancellation shared by operation runners."""

from __future__ import annotations

import contextlib
import logging
import math
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol

from wgsextract_cli.core import execution_context

# Exit code of a cancelled operation, as for a CLI run stopped with Ctrl-C.
EXIT_CANCELLED = 130

StepStatus = Literal["planned", "running", "skipped", "succeeded", "failed"]


@dataclass(frozen=True)
class WorkingCopyUse:
    key: str
    bytes: int
    idle_hours: float


def _sanitize_rate(value: float | None) -> float | None:
    if value is None or not math.isfinite(value) or value < 0:
        return None
    return float(value)


@dataclass(frozen=True)
class ProgressEvent:
    """One progress report. Fractions (0.0 to 1.0) from start/finish describe
    the whole operation; other fractions measure only the reported activity.

    Stages so far: ``start`` and ``finish`` (the command name, 0.0 and
    1.0), ``tool`` (an external tool is starting), ``step`` (a resumable
    workflow runs or skips one of its steps, and why), ``heartbeat`` (a
    periodic count from a long tool run, such as ``"1,200/5,000 reads"``, with
    the fraction of that run done when the total is known) and ``contig`` (a
    per-contig worker finished, such as ``"chr2 (3/25 contigs)"``, with the
    fraction of the contigs' bases done so far, or of the contigs when their
    lengths are not known, as in ``microarray``). More stages may be added."""

    stage: str
    message: str = ""
    fraction: float | None = None
    step: str | None = None
    step_status: StepStatus | None = None
    bytes_done: int | None = None
    bytes_total: int | None = None
    eta_s: float | None = None
    working_copy: WorkingCopyUse | None = None
    bytes_per_second: float | None = None

    def __post_init__(self) -> None:
        sanitized = _sanitize_rate(self.bytes_per_second)
        if sanitized is not self.bytes_per_second:
            object.__setattr__(self, "bytes_per_second", sanitized)


class ProgressCallback(Protocol):
    """Receives progress events, from the calling thread or a worker thread."""

    def __call__(self, event: ProgressEvent, /) -> None: ...


class CancelToken:
    """Cooperative cancellation of a running operation.

    ``cancel()`` may be called from any thread. It stops the operation's
    external tools at once and makes the operation fail as cancelled at its
    next checkpoint. A token belongs to one operation.
    """

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._callbacks: list[Callable[[], None]] = []
        self._committed = False

    def cancel(self) -> None:
        with self._lock:
            if self._event.is_set() or self._committed:
                return
            self._event.set()
            callbacks = list(self._callbacks)
        for callback in callbacks:
            try:
                callback()
            except Exception:
                logging.debug("Cancel callback failed.", exc_info=True)

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def is_set(self) -> bool:
        """Alias of ``cancelled``, so a token works where a ``threading.Event`` does."""
        return self.cancelled

    def raise_if_cancelled(self) -> None:
        if self.cancelled:
            raise Cancelled("Cancelled.")

    def commit(self) -> None:
        """Check cancellation and close the cancellation window before publishing."""
        with self._lock:
            self.raise_if_cancelled()
            self._committed = True

    def on_cancel(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Call ``callback`` on cancellation (at once if already cancelled);
        returns a function that unregisters it."""
        with self._lock:
            if not self._event.is_set():
                self._callbacks.append(callback)
                return lambda: self._remove(callback)
        callback()
        return lambda: None

    def _remove(self, callback: Callable[[], None]) -> None:
        with self._lock, contextlib.suppress(ValueError):
            self._callbacks.remove(callback)


class Cancelled(Exception):
    """Raised inside an operation when its ``CancelToken`` was cancelled."""


def report(
    stage: str,
    message: str = "",
    fraction: float | None = None,
    *,
    step: str | None = None,
    step_status: StepStatus | None = None,
    bytes_done: int | None = None,
    bytes_total: int | None = None,
    eta_s: float | None = None,
    working_copy: WorkingCopyUse | None = None,
    bytes_per_second: float | None = None,
) -> None:
    """Send a progress event to the running operation's callback, if any."""
    callback = execution_context.current().progress
    if callback is None:
        return
    try:
        callback(
            ProgressEvent(
                stage=stage,
                message=message,
                fraction=fraction,
                step=step,
                step_status=step_status,
                bytes_done=bytes_done,
                bytes_total=bytes_total,
                eta_s=eta_s,
                working_copy=working_copy,
                bytes_per_second=_sanitize_rate(bytes_per_second),
            )
        )
    except Exception:
        logging.debug("Progress callback failed.", exc_info=True)


def checkpoint() -> None:
    """Raise ``Cancelled`` if the running operation was cancelled."""
    from wgsextract_cli.core import stop

    stop.checkpoint()
    token = execution_context.current().cancel
    if token is not None:
        token.raise_if_cancelled()


def cancel_event() -> CancelToken | None:
    """The running operation's token, for ``run_pipeline(cancel_event=...)``."""
    return execution_context.current().cancel

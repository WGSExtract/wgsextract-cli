"""Cooperative checkpoints for the process-wide CLI stop request."""

import signal
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import (
    FIRST_COMPLETED,
    FIRST_EXCEPTION,
    Future,
    as_completed,
    wait,
)
from contextlib import contextmanager
from types import FrameType
from typing import TypeVar

from wgsextract_cli.core.execution_context import context_thread, current

signum: int | None = None
_delivered = False
_installed = False
_T = TypeVar("_T")


def reset(*, installed: bool = False) -> None:
    global signum, _delivered, _installed
    signum = None
    _delivered = False
    _installed = installed


def install_signal_handlers() -> None:
    import signal

    reset(installed=True)

    def signal_handler(received: int, frame: FrameType | None) -> None:
        global signum
        if signum is None:
            signum = received

    signal.signal(signal.SIGTERM, signal_handler)
    signal.signal(signal.SIGINT, signal_handler)


@contextmanager
def signal_handlers() -> Iterator[None]:
    import signal

    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    install_signal_handlers()
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        reset()


def requested() -> bool:
    return signum is not None


def child_exit_code(returncode: int) -> int | None:
    """Translate a child interrupt to the corresponding CLI cancellation exit."""
    # Windows reports CTRL_C_EVENT/CTRL_BREAK_EVENT as STATUS_CONTROL_C_EXIT.
    if returncode in {0xC000013A, -1073741510}:
        return 128 + signal.SIGINT
    for sig in (signal.SIGINT, signal.SIGTERM):
        if returncode in {-sig, 128 + sig}:
            return 128 + sig
    return None


def propagate_child_stop(returncode: int | None) -> None:
    if signum is not None:
        raise SystemExit(128 + signum)
    op_signals = sys.modules.get(f"{__package__}.operation_signals")
    op_checkpoint = getattr(op_signals, "checkpoint", None)
    if callable(op_checkpoint):
        op_checkpoint()
    else:
        checkpoint()
        token = current().cancel
        if token is not None:
            token.raise_if_cancelled()
    if returncode is not None and (code := child_exit_code(returncode)):
        raise SystemExit(code)


def checkpoints_enabled() -> bool:
    return _installed and not _delivered and on_main_thread()


def on_main_thread() -> bool:
    return threading.current_thread() is threading.main_thread()


def checkpoint() -> None:
    global _delivered
    if requested() and checkpoints_enabled():
        # Wake normal exception handling once; subsequent waits may be cleanup.
        _delivered = True
        raise KeyboardInterrupt


def completed(futures: Iterable[Future[_T]]) -> Iterator[Future[_T]]:
    """Keep the caller's existing worker cancellation path reachable."""
    if not checkpoints_enabled():
        yield from as_completed(futures)
        return
    pending = set(futures)
    while pending:
        checkpoint()
        done, pending = wait(pending, timeout=0.1, return_when=FIRST_COMPLETED)
        checkpoint()
        yield from done


def interruptible_result(future: Future[_T]) -> _T:
    """Wait for a future even when a library caller uses stock SIGINT handling."""
    while not future.done():
        checkpoint()
        wait((future,), timeout=0.1)
    checkpoint()
    return future.result()


def wait_for_futures(
    futures: Iterable[Future[_T]], *, return_when: str, timeout: float | None = None
) -> tuple[set[Future[_T]], set[Future[_T]]]:
    if not checkpoints_enabled():
        return wait(futures, timeout=timeout, return_when=return_when)
    all_futures = tuple(futures)
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        checkpoint()
        delay = (
            0.1 if deadline is None else min(0.1, max(0.0, deadline - time.monotonic()))
        )
        found = wait(all_futures, timeout=delay, return_when=return_when)
        checkpoint()
        done, pending = found
        if (
            not pending
            or (return_when == FIRST_COMPLETED and done)
            or (
                return_when == FIRST_EXCEPTION
                and any(
                    not future.cancelled() and future.exception() is not None
                    for future in done
                )
            )
            or (deadline is not None and time.monotonic() >= deadline)
        ):
            return done, pending


def wait_for_io(
    operation: Callable[[], _T], *, unblock: Callable[[], None] | None = None
) -> _T:
    """Keep the main thread responsive while a caller owns blocking streams.

    The caller must unblock the I/O in its exception path (e.g. stop the
    subprocess that supplies a pipe).
    """
    if not checkpoints_enabled():
        return operation()
    checkpoint()
    result: Future[_T] = Future()

    def perform() -> None:
        try:
            result.set_result(operation())
        except BaseException as error:
            result.set_exception(error)

    context_thread(perform, daemon=True).start()
    return wait_for_result(result, unblock=unblock)


def wait_for_result(
    result: Future[_T], *, unblock: Callable[[], None] | None = None
) -> _T:
    try:
        while not result.done():
            checkpoint()
            wait([result], timeout=0.1)
        checkpoint()
    except KeyboardInterrupt:
        if unblock is not None:
            unblock()
            wait([result], timeout=2)
        raise
    return result.result()

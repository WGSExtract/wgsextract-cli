"""Cooperative checkpoints for the process-wide CLI stop request."""

import threading
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import FIRST_COMPLETED, Future, as_completed, wait
from typing import TypeVar

from wgsextract_cli.core.execution_context import context_thread

signum: int | None = None
_delivered = False
_installed = False
_T = TypeVar("_T")


def reset(*, installed: bool = False) -> None:
    global signum, _delivered, _installed
    signum = None
    _delivered = False
    _installed = installed


def requested() -> bool:
    return signum is not None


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

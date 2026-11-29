"""Thread pools that carry the submitting operation's context into workers."""

import contextvars
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor  # noqa: TID251
from concurrent.futures import TimeoutError as FutureTimeoutError
from types import TracebackType
from typing import Any, TypeVar

T = TypeVar("T")


class _ContextFuture(Future[T]):
    """Run done-callbacks in the context in which they were added."""

    def add_done_callback(self, fn: Callable[[Future[T]], object]) -> None:
        context = contextvars.copy_context()
        super().add_done_callback(lambda future: context.run(fn, future))

    def result(self, timeout: float | None = None) -> T:
        from wgsextract_cli.core import stop

        if not stop.checkpoints_enabled():
            return super().result(timeout)
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            stop.checkpoint()
            remaining = (
                0.1 if deadline is None else max(0.0, deadline - time.monotonic())
            )
            try:
                return super().result(min(0.1, remaining))
            except FutureTimeoutError:
                if self.done():
                    # Completion can race the poll timeout. Get the task's
                    # actual result, including any TimeoutError it raised.
                    return super().result(timeout=0)
                if deadline is not None and time.monotonic() >= deadline:
                    raise


class ContextThreadPoolExecutor(ThreadPoolExecutor):
    """Run tasks with the submitting operation's result, cancellation and settings."""

    def submit(self, fn: Callable[..., T], /, *args: Any, **kwargs: Any) -> Future[T]:
        future = super().submit(contextvars.copy_context().run, fn, *args, **kwargs)
        # The executor makes a plain Future; give it context-bound callbacks
        # before anyone can add one.
        future.__class__ = _ContextFuture
        return future

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        from wgsextract_cli.core import stop
        from wgsextract_cli.core.execution_context import current
        from wgsextract_cli.core.process_registry import proc_registry

        scope = current().process_scope
        if scope is not None and stop.requested() and stop.on_main_thread():
            # Kill scoped tools before joining workers that may be reading
            # their output. Reject launches racing against cancellation.
            proc_registry.cancel(scope)
            try:
                self.shutdown(wait=True, cancel_futures=True)
            finally:
                proc_registry.accept_new(scope)
        else:
            super().__exit__(exc_type, exc, tb)

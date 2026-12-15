"""Thread pools that carry the submitting operation's context into workers."""

import contextvars
import sys
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor  # noqa: TID251
from concurrent.futures import TimeoutError as FutureTimeoutError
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

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        from wgsextract_cli.core import stop
        from wgsextract_cli.core.execution_context import current

        scope = current().process_scope
        if (
            not wait
            or not stop.on_main_thread()
            or (not stop.requested() and not stop.checkpoints_enabled())
        ):
            super().shutdown(wait, cancel_futures=cancel_futures)
            return

        try:
            if stop.requested():
                stop.checkpoint()
                return
            super().shutdown(wait=False, cancel_futures=cancel_futures)
            # The executor owns the threads (including callbacks after a
            # Future is done). Its public wait=True join cannot be polled.
            for worker in self._threads:
                while worker.is_alive():
                    stop.checkpoint()
                    worker.join(timeout=0.1)
            stop.checkpoint()
        finally:
            if stop.requested():
                self._cancel_and_join(scope)

    def _cancel_and_join(self, scope: object | None) -> None:
        # Reject launches racing against cancellation before joining workers.
        # Read process_registry dynamically from sys.modules so this executor
        # does not pull the process registry into the execution_context cycle;
        # polling worker join plus a final pass after workers exit also catches
        # a worker that lazily imports process_registry, spawns a child, and
        # exits during its final join().
        cancelled_registries: list[Any] = []

        def _cancel_loaded() -> None:
            mod = sys.modules.get(f"{__package__}.process_registry")
            registry = getattr(mod, "proc_registry", None)
            if registry is not None and registry not in cancelled_registries:
                cancelled_registries.append(registry)
                registry.cancel(scope)

        try:
            _cancel_loaded()
            super().shutdown(wait=False, cancel_futures=True)
            for worker in self._threads:
                while worker.is_alive():
                    _cancel_loaded()
                    worker.join(timeout=0.1)
            super().shutdown(wait=True, cancel_futures=True)
            _cancel_loaded()
        finally:
            for registry in cancelled_registries:
                registry.accept_new(scope)

    def finish_launch(self) -> None:
        """Join a launch worker before its caller handles interruption."""
        super().shutdown(wait=True)

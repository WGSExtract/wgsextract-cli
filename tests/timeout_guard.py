"""Zero-dependency per-test timeout guard for pytest (Linux, macOS, Windows).

Uses a single lock-synchronized ``threading.Timer`` mechanism across all
platforms without touching ``SIGALRM`` / ``ITIMER_REAL``, enforces one shared
monotonic deadline across ``setup`` + ``call`` + ``teardown``, detects late
debugger attachment on the guarded thread, and dumps all thread tracebacks with
``faulthandler`` before failing or escalating a hung test.
"""

from __future__ import annotations

import _thread
import ctypes
import faulthandler
import math
import os
import signal
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import pytest

DEFAULT_TEST_TIMEOUT_SECONDS: float = 420.0
_HARD_EXIT_GRACE_SECONDS: float = 5.0
_ASYNC_EXC_GRACE_SECONDS: float = 0.05
_INTERRUPT_RETRY_INTERVAL_SECONDS: float = 0.25

_DEBUGGER_MODULES = (
    "bdb",
    "pdb",
    "ipdb",
    "pudb",
    "pydevd",
    "_pydevd_bundle",
    "debugpy",
    "web_pdb",
    "rpdb",
)

_ACTIVE_LOCK = threading.Lock()
_ACTIVE_GUARDS: dict[int, tuple[int | None, Callable[[], None]]] = {}
_NEXT_TOKEN = 0
_SAVED_SETTRACE: Callable[[Any], None] | None = None
_STDERR_FD_KEY = pytest.StashKey[int]()
_ITEM_BUDGET_KEY = pytest.StashKey["ItemTimeoutBudget"]()


class TestTimeoutError(BaseException):
    """Raised when a pytest setup/call/teardown phase exceeds its timeout.

    Inherits from ``BaseException`` rather than ``Exception`` so broad
    ``except Exception:`` blocks in tested code cannot swallow a timeout.
    """


@dataclass
class ItemTimeoutBudget:
    """Shared monotonic deadline across one pytest item's setup/call/teardown."""

    total_timeout: float
    deadline: float
    cleanup_grace: float
    expired: bool = False

    def mark_expired(self) -> None:
        self.expired = True


def parse_test_timeout(value: str) -> float:
    """Parse ``--test-timeout`` seconds (0 disables the timeout)."""
    try:
        seconds = float(value)
    except ValueError as exc:
        raise ValueError(
            f"expected a non-negative finite number of seconds, got {value!r}"
        ) from exc
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError(
            f"expected a non-negative finite number of seconds, got {value!r}"
        )
    return seconds


def resolve_test_timeout(item: pytest.Item) -> float:
    """Compute the effective per-test timeout in seconds for ``item``."""
    default_timeout = float(item.config.getoption("--test-timeout"))
    if default_timeout <= 0:
        return 0.0
    marker = item.get_closest_marker("timeout")
    if marker is None:
        return default_timeout
    if marker.args:
        raw = marker.args[0]
    elif "timeout" in marker.kwargs:
        raw = marker.kwargs["timeout"]
    else:
        raise pytest.UsageError(
            f"{item.nodeid}: pytest.mark.timeout requires a timeout in seconds"
        )
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        raise pytest.UsageError(
            f"{item.nodeid}: pytest.mark.timeout expected a number, got {raw!r}"
        )
    seconds = float(raw)
    if not math.isfinite(seconds) or seconds < 0:
        raise pytest.UsageError(
            f"{item.nodeid}: pytest.mark.timeout expected >= 0, got {raw!r}"
        )
    return seconds


def _matches_debugger_name(name: str) -> bool:
    if not name:
        return False
    lowered = name.lower()
    for prefix in _DEBUGGER_MODULES:
        if (
            lowered == prefix
            or lowered.startswith(f"{prefix}.")
            or f"'{prefix}" in lowered
            or f" {prefix}." in lowered
        ):
            return True
    return False


def _is_debugger_trace(trace: object) -> bool:
    if trace is None:
        return False
    candidates = (
        getattr(trace, "__module__", "") or "",
        getattr(getattr(trace, "__self__", None).__class__, "__module__", "") or "",
        repr(trace),
    )
    return any(_matches_debugger_name(candidate) for candidate in candidates)


def _thread_has_debugger(thread_id: int | None) -> bool:
    """Inspect a specific thread's frame stack for an attached debugger."""
    if thread_id is None:
        return False
    frame = sys._current_frames().get(thread_id)
    while frame is not None:
        if _is_debugger_trace(frame.f_trace):
            return True
        module_name = frame.f_globals.get("__name__", "")
        if isinstance(module_name, str) and _matches_debugger_name(module_name):
            return True
        frame = frame.f_back
    return False


def debugger_active(
    config: pytest.Config | None = None,
    *,
    thread_id: int | None = None,
) -> bool:
    """Return True when PDB or an IDE debugger is active on the guarded thread."""
    if config is not None and config.getoption("usepdb", False):
        return True
    if hasattr(sys, "monitoring"):
        if sys.monitoring.get_tool(sys.monitoring.DEBUGGER_ID) is not None:
            return True
    if thread_id is None or thread_id == threading.get_ident():
        if _is_debugger_trace(sys.gettrace()):
            return True
    return _thread_has_debugger(thread_id)


def _stderr_fd(config: pytest.Config | None = None) -> int | None:
    if config is not None and _STDERR_FD_KEY in config.stash:
        return config.stash[_STDERR_FD_KEY]
    for stream in (sys.__stderr__, sys.stderr):
        if stream is None:
            continue
        try:
            fd = stream.fileno()
        except (AttributeError, ValueError, OSError):
            continue
        if fd >= 0:
            return fd
    return None


def configure_stderr_fd(config: pytest.Config) -> None:
    """Duplicate the real stderr fd before pytest's per-test FD capture starts."""
    fd = _stderr_fd()
    if fd is None:
        return
    try:
        config.stash[_STDERR_FD_KEY] = os.dup(fd)
    except OSError:
        pass


def unconfigure_stderr_fd(config: pytest.Config) -> None:
    """Close the duplicated stderr fd saved during ``pytest_configure``."""
    fd = config.stash.get(_STDERR_FD_KEY, None)
    if fd is None:
        return
    del config.stash[_STDERR_FD_KEY]
    try:
        os.close(fd)
    except OSError:
        pass


def dump_tracebacks(message: str, config: pytest.Config | None = None) -> None:
    """Write a timeout banner and all-thread traceback dump to stderr."""
    fd = _stderr_fd(config)
    if fd is None:
        return
    try:
        os.write(fd, f"\n[test-timeout] {message}\n".encode("utf-8", errors="replace"))
        faulthandler.dump_traceback(file=fd, all_threads=True)
    except (AttributeError, ValueError, OSError):
        pass


def _cancel_guards_for_thread(thread_id: int) -> None:
    """Cancel active timeout guards belonging to ``thread_id``."""
    with _ACTIVE_LOCK:
        cancellers = [
            cancel
            for guarded_tid, cancel in _ACTIVE_GUARDS.values()
            if guarded_tid == thread_id
        ]
    for cancel in cancellers:
        try:
            cancel()
        except OSError:
            pass


def _tracked_settrace(function: Any) -> None:
    real_settrace = _SAVED_SETTRACE
    if _is_debugger_trace(function):
        _cancel_guards_for_thread(threading.get_ident())
    if real_settrace is not None:
        real_settrace(function)


def _register_canceller(thread_id: int | None, cancel: Callable[[], None]) -> int:
    global _NEXT_TOKEN, _SAVED_SETTRACE
    with _ACTIVE_LOCK:
        _NEXT_TOKEN += 1
        token = _NEXT_TOKEN
        if not _ACTIVE_GUARDS and sys.settrace is not _tracked_settrace:
            _SAVED_SETTRACE = sys.settrace
            sys.settrace = _tracked_settrace
        _ACTIVE_GUARDS[token] = (thread_id, cancel)
        return token


def _unregister_canceller(token: int) -> None:
    global _SAVED_SETTRACE
    with _ACTIVE_LOCK:
        _ACTIVE_GUARDS.pop(token, None)
        if (
            not _ACTIVE_GUARDS
            and _SAVED_SETTRACE is not None
            and sys.settrace is _tracked_settrace
        ):
            sys.settrace = _SAVED_SETTRACE
            _SAVED_SETTRACE = None


def active_timeout_count() -> int:
    """Return the number of currently armed per-test timeout guards."""
    with _ACTIVE_LOCK:
        return len(_ACTIVE_GUARDS)


def cancel_active_timeouts() -> None:
    """Disarm any active timeout guards (for example before entering PDB)."""
    with _ACTIVE_LOCK:
        cancellers = [cancel for _, cancel in _ACTIVE_GUARDS.values()]
    for cancel in cancellers:
        try:
            cancel()
        except OSError:
            pass


def _inject_async_exception(thread_id: int, exc_type: type[BaseException]) -> int:
    res = int(
        ctypes.pythonapi.PyThreadState_SetAsyncExc(
            ctypes.c_ulong(thread_id),
            ctypes.py_object(exc_type),
        )
    )
    if res > 1:
        ctypes.pythonapi.PyThreadState_SetAsyncExc(
            ctypes.c_ulong(thread_id),
            ctypes.c_void_p(0),
        )
    return res


def _clear_async_exception(thread_id: int) -> None:
    ctypes.pythonapi.PyThreadState_SetAsyncExc(
        ctypes.c_ulong(thread_id),
        ctypes.c_void_p(0),
    )


def _default_hard_exit_grace(budget_seconds: float) -> float:
    return min(_HARD_EXIT_GRACE_SECONDS, max(0.5, budget_seconds * 2.0))


def _default_cleanup_grace(budget_seconds: float) -> float:
    return min(30.0, max(0.5, budget_seconds * 0.25))


class _PhaseTimerGuard:
    """Lock-synchronized timer guard for one guarded test phase."""

    def __init__(
        self,
        *,
        timeout: float,
        message: str,
        target_ident: int | None,
        is_main_thread: bool,
        config: pytest.Config | None,
        hard_exit_grace: float,
        dump_fn: Callable[[str], None],
        on_timeout: Callable[[], None] | None,
    ) -> None:
        self._lock = threading.Lock()
        self._done = threading.Event()
        self._exited = False
        self._cancelled = False
        self._timed_out = False
        self._async_exc_injected = False
        self._timeout = timeout
        self._message = message
        self._target_ident = target_ident
        self._is_main_thread = is_main_thread
        self._config = config
        self._hard_exit_grace = hard_exit_grace
        self._dump_fn = dump_fn
        self._on_timeout_cb = on_timeout
        self._timer: threading.Timer | None = None
        self._token: int | None = None

    @property
    def timed_out(self) -> bool:
        with self._lock:
            return self._timed_out

    def start(self) -> None:
        self._token = _register_canceller(self._target_ident, self.cancel)
        timer = threading.Timer(self._timeout, self._fire)
        timer.daemon = True
        with self._lock:
            if self._exited or self._cancelled:
                token = self._token
                self._token = None
                if token is not None:
                    _unregister_canceller(token)
                return
            self._timer = timer
            timer.start()

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            self._done.set()
            if self._timer is not None:
                self._timer.cancel()
            if self._async_exc_injected and self._target_ident is not None:
                _clear_async_exception(self._target_ident)
                self._async_exc_injected = False
            token = self._token
            self._token = None
        if token is not None:
            _unregister_canceller(token)

    def exit(self) -> None:
        with self._lock:
            if self._exited:
                return
            self._exited = True
            self._done.set()
            if self._timer is not None:
                self._timer.cancel()
            if self._async_exc_injected and self._target_ident is not None:
                _clear_async_exception(self._target_ident)
                self._async_exc_injected = False
            token = self._token
            self._token = None
        if token is not None:
            _unregister_canceller(token)

    def _still_active_locked(self) -> bool:
        if self._exited or self._cancelled:
            return False
        if debugger_active(self._config, thread_id=self._target_ident):
            self._cancelled = True
            self._done.set()
            return False
        return True

    def _interrupt_guarded_thread_locked(self) -> None:
        if self._is_main_thread:
            if hasattr(signal, "pthread_kill") and self._target_ident is not None:
                try:
                    signal.pthread_kill(self._target_ident, signal.SIGINT)
                    return
                except (OSError, ValueError):
                    pass
            _thread.interrupt_main()
        elif self._target_ident is not None:
            _inject_async_exception(self._target_ident, TestTimeoutError)
            self._async_exc_injected = True

    def _fire(self) -> None:
        with self._lock:
            if not self._still_active_locked():
                return
            self._timed_out = True
            on_timeout_cb = self._on_timeout_cb
        if on_timeout_cb is not None:
            on_timeout_cb()

        # Run potentially slow traceback dumping outside self._lock so normal
        # phase exit is never blocked, then re-verify under self._lock before
        # injecting, interrupting, or escalating.
        self._dump_fn(self._message)

        with self._lock:
            if not self._still_active_locked():
                return
            if self._target_ident is not None:
                _inject_async_exception(self._target_ident, TestTimeoutError)
                self._async_exc_injected = True

        if self._done.wait(_ASYNC_EXC_GRACE_SECONDS):
            return

        with self._lock:
            if not self._still_active_locked():
                return
            if self._async_exc_injected and self._target_ident is not None:
                _clear_async_exception(self._target_ident)
                self._async_exc_injected = False
            self._interrupt_guarded_thread_locked()

        if self._hard_exit_grace <= 0:
            return

        escalation_deadline = time.monotonic() + self._hard_exit_grace
        while True:
            remaining = escalation_deadline - time.monotonic()
            if remaining <= 0:
                break
            if self._done.wait(min(remaining, _INTERRUPT_RETRY_INTERVAL_SECONDS)):
                return
            with self._lock:
                if not self._still_active_locked():
                    return
                self._interrupt_guarded_thread_locked()

        with self._lock:
            if not self._still_active_locked():
                return
            self._dump_fn(
                f"{self._message} (uninterruptible after "
                f"{self._hard_exit_grace:g}s; exiting worker)"
            )
            os._exit(1)


@contextmanager
def enforce_test_timeout(
    timeout: float,
    *,
    phase: str,
    nodeid: str,
    config: pytest.Config | None = None,
    total_budget: float | None = None,
    hard_exit_grace: float | None = None,
    dump_fn: Callable[[str], None] | None = None,
    on_timeout: Callable[[], None] | None = None,
) -> Iterator[None]:
    """Fail cleanly with a faulthandler dump if a test phase exceeds ``timeout``."""
    target_ident = threading.current_thread().ident
    if timeout <= 0 or debugger_active(config, thread_id=target_ident):
        yield
        return

    if total_budget is not None:
        message = (
            f"Test {phase} timed out after {total_budget:g}s total budget "
            f"({timeout:.2f}s remaining in {phase}) ({nodeid})"
        )
    else:
        message = f"Test {phase} timed out after {timeout:g}s ({nodeid})"

    effective_grace = (
        _default_hard_exit_grace(total_budget if total_budget is not None else timeout)
        if hard_exit_grace is None
        else hard_exit_grace
    )
    resolved_dump_fn = (
        dump_fn
        if dump_fn is not None
        else (lambda msg: dump_tracebacks(msg, config=config))
    )

    guard = _PhaseTimerGuard(
        timeout=timeout,
        message=message,
        target_ident=target_ident,
        is_main_thread=threading.current_thread() is threading.main_thread(),
        config=config,
        hard_exit_grace=effective_grace,
        dump_fn=resolved_dump_fn,
        on_timeout=on_timeout,
    )
    guard.start()
    try:
        try:
            yield
        finally:
            guard.exit()
    except TestTimeoutError as exc:
        if not exc.args:
            exc.args = (message,)
        raise
    except KeyboardInterrupt as exc:
        if guard.timed_out:
            raise TestTimeoutError(message) from exc
        raise
    finally:
        guard.exit()


def _get_or_create_item_budget(item: pytest.Item) -> ItemTimeoutBudget:
    budget = item.stash.get(_ITEM_BUDGET_KEY, None)
    if budget is None:
        total_timeout = resolve_test_timeout(item)
        budget = ItemTimeoutBudget(
            total_timeout=total_timeout,
            deadline=time.monotonic() + total_timeout,
            cleanup_grace=_default_cleanup_grace(total_timeout),
        )
        item.stash[_ITEM_BUDGET_KEY] = budget
    return budget


def _clear_item_budget(item: pytest.Item) -> None:
    if _ITEM_BUDGET_KEY in item.stash:
        del item.stash[_ITEM_BUDGET_KEY]


@contextmanager
def enforce_item_phase_timeout(item: pytest.Item, *, phase: str) -> Iterator[None]:
    """Enforce one shared monotonic deadline across setup, call, and teardown."""
    budget = _get_or_create_item_budget(item)
    try:
        target_ident = threading.current_thread().ident
        if budget.total_timeout <= 0 or debugger_active(
            item.config, thread_id=target_ident
        ):
            yield
            return

        remaining = budget.deadline - time.monotonic()
        if phase == "teardown":
            if budget.expired:
                # An earlier phase already failed with timeout; give fixtures a
                # bounded grace window to clean up without hanging indefinitely.
                with enforce_test_timeout(
                    budget.cleanup_grace,
                    phase="teardown",
                    nodeid=item.nodeid,
                    config=item.config,
                ):
                    yield
                return
            if remaining <= 0:
                message = (
                    f"Test teardown timed out after {budget.total_timeout:g}s "
                    f"total budget ({item.nodeid})"
                )
                with enforce_test_timeout(
                    budget.cleanup_grace,
                    phase="teardown",
                    nodeid=item.nodeid,
                    config=item.config,
                ):
                    yield
                budget.mark_expired()
                dump_tracebacks(message, config=item.config)
                raise TestTimeoutError(message)
            with enforce_test_timeout(
                remaining,
                phase="teardown",
                nodeid=item.nodeid,
                config=item.config,
                total_budget=budget.total_timeout,
                on_timeout=budget.mark_expired,
            ):
                yield
            return

        if remaining <= 0:
            budget.mark_expired()
            message = (
                f"Test {phase} timed out after {budget.total_timeout:g}s "
                f"total budget ({item.nodeid})"
            )
            dump_tracebacks(message, config=item.config)
            raise TestTimeoutError(message)

        with enforce_test_timeout(
            remaining,
            phase=phase,
            nodeid=item.nodeid,
            config=item.config,
            total_budget=budget.total_timeout,
            on_timeout=budget.mark_expired,
        ):
            yield
    finally:
        if phase == "teardown":
            _clear_item_budget(item)

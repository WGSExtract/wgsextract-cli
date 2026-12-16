"""Zero-dependency per-test timeout guard for pytest (Linux, macOS, Windows).

Dumps all thread tracebacks with ``faulthandler`` before failing a hung test
phase so CI jobs never run to their 48-minute limit without diagnostic output.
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
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import pytest

DEFAULT_TEST_TIMEOUT_SECONDS: float = 420.0
_HARD_EXIT_GRACE_SECONDS: float = 5.0
_MAIN_THREAD_INTERRUPT_GRACE_SECONDS: float = 0.25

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
_ACTIVE_CANCELLERS: dict[int, Callable[[], None]] = {}
_NEXT_TOKEN = 0
_STDERR_FD_KEY = pytest.StashKey[int]()


class TestTimeoutError(BaseException):
    """Raised when a pytest setup/call/teardown phase exceeds its timeout.

    Inherits from ``BaseException`` rather than ``Exception`` so broad
    ``except Exception:`` blocks in tested code cannot swallow a timeout.
    """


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


def debugger_active(config: pytest.Config | None = None) -> bool:
    """Return True when PDB or an IDE debugger trace is active."""
    if config is not None and config.getoption("usepdb", False):
        return True
    trace = sys.gettrace()
    if trace is None:
        return False
    candidates = [
        getattr(trace, "__module__", "") or "",
        getattr(
            getattr(trace, "__self__", None).__class__,
            "__module__",
            "",
        )
        or "",
        repr(trace).lower(),
    ]
    for candidate in candidates:
        for prefix in _DEBUGGER_MODULES:
            if (
                candidate == prefix
                or candidate.startswith(f"{prefix}.")
                or f"'{prefix}" in candidate
                or f" {prefix}." in candidate
            ):
                return True
    return False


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


def _register_canceller(cancel: Callable[[], None]) -> int:
    global _NEXT_TOKEN
    with _ACTIVE_LOCK:
        _NEXT_TOKEN += 1
        token = _NEXT_TOKEN
        _ACTIVE_CANCELLERS[token] = cancel
        return token


def _unregister_canceller(token: int) -> None:
    with _ACTIVE_LOCK:
        _ACTIVE_CANCELLERS.pop(token, None)


def cancel_active_timeouts() -> None:
    """Disarm any active timeout guards (for example before entering PDB)."""
    with _ACTIVE_LOCK:
        cancellers = list(_ACTIVE_CANCELLERS.values())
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


@contextmanager
def enforce_test_timeout(
    timeout: float,
    *,
    phase: str,
    nodeid: str,
    config: pytest.Config | None = None,
    use_signal: bool | None = None,
    hard_exit_grace: float = _HARD_EXIT_GRACE_SECONDS,
) -> Iterator[None]:
    """Fail cleanly with a faulthandler dump if a test phase exceeds ``timeout``."""
    if timeout <= 0 or debugger_active(config):
        yield
        return

    message = f"Test {phase} timed out after {timeout:g}s ({nodeid})"
    signal_supported = (
        hasattr(signal, "SIGALRM")
        and hasattr(signal, "setitimer")
        and threading.current_thread() is threading.main_thread()
    )
    use_sigalrm = (
        signal_supported if use_signal is None else (use_signal and signal_supported)
    )

    if use_sigalrm:
        disarmed = False

        def _handle_alarm(_signum: int, _frame: Any) -> None:
            if disarmed or debugger_active(config):
                return
            dump_tracebacks(message, config=config)
            raise TestTimeoutError(message)

        def _cancel_signal() -> None:
            nonlocal disarmed
            disarmed = True
            signal.setitimer(signal.ITIMER_REAL, 0)

        prev_handler = signal.getsignal(signal.SIGALRM)
        prev_timer = signal.getitimer(signal.ITIMER_REAL)
        token = _register_canceller(_cancel_signal)
        signal.signal(signal.SIGALRM, _handle_alarm)
        signal.setitimer(signal.ITIMER_REAL, timeout)
        try:
            yield
        finally:
            disarmed = True
            _unregister_canceller(token)
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, prev_handler)
            if prev_timer != (0.0, 0.0):
                signal.setitimer(signal.ITIMER_REAL, *prev_timer)
        return

    target_ident = threading.current_thread().ident
    is_main_thread = threading.current_thread() is threading.main_thread()
    done = threading.Event()
    timed_out = threading.Event()

    def _on_timeout() -> None:
        if done.is_set() or debugger_active(config):
            return
        timed_out.set()
        dump_tracebacks(message, config=config)
        if target_ident is not None:
            _inject_async_exception(target_ident, TestTimeoutError)
        if is_main_thread and not done.wait(_MAIN_THREAD_INTERRUPT_GRACE_SECONDS):
            _thread.interrupt_main()
        if hard_exit_grace > 0 and not done.wait(hard_exit_grace):
            dump_tracebacks(
                f"{message} (uninterruptible after {hard_exit_grace:g}s; exiting worker)",
                config=config,
            )
            os._exit(1)

    timer = threading.Timer(timeout, _on_timeout)
    timer.daemon = True

    def _cancel_timer() -> None:
        done.set()
        timer.cancel()

    token = _register_canceller(_cancel_timer)
    timer.start()
    try:
        yield
    except TestTimeoutError as exc:
        if not exc.args:
            exc.args = (message,)
        raise
    except KeyboardInterrupt as exc:
        if timed_out.is_set():
            raise TestTimeoutError(message) from exc
        raise
    finally:
        done.set()
        timer.cancel()
        _unregister_canceller(token)

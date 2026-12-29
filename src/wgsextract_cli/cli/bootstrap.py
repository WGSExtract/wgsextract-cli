import logging
import os
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, TextIO

from wgsextract_cli.core import stop
from wgsextract_cli.core.stop import (
    install_signal_handlers as install_signal_handlers,
)

SIGNAL_EXPLANATIONS = {
    "SIGHUP": "terminal or parent session closed",
    "SIGINT": "interrupt from keyboard, usually Ctrl+C",
    "SIGQUIT": "quit from keyboard, usually Ctrl+\\",
    "SIGKILL": "force kill; cannot be caught or cleaned up",
    "SIGTERM": "normal termination request from kill or a process manager",
}


@contextmanager
def signal_handlers() -> Iterator[None]:
    from wgsextract_cli.core.process_registry import proc_registry

    with stop.signal_handlers(), proc_registry.track_detached_tools():
        yield


def received_stop_signal() -> int | None:
    """The CLI's stop request, retained through command cleanup."""
    return stop.signum


def describe_signal(signum: int) -> str:
    """Return a concise user-facing explanation for a signal number."""
    import signal

    try:
        signal_name = signal.Signals(signum).name
    except ValueError:
        return f"signal {signum}: unknown signal"

    explanation = SIGNAL_EXPLANATIONS.get(signal_name, "process signal")
    return f"signal {signum} ({signal_name}: {explanation})"


def _parent_process_is_alive(parent_pid: int) -> bool:
    import psutil

    return parent_pid > 0 and bool(psutil.pid_exists(parent_pid))


class EmojiFormatter(logging.Formatter):
    """Custom formatter to add emojis to log levels."""

    LEVEL_EMOJIS = {
        logging.DEBUG: "🔍",
        logging.INFO: "ℹ️",
        logging.WARNING: "⚠️",
        logging.ERROR: "❌",
        logging.CRITICAL: "🚨",
    }

    def format(self, record: logging.LogRecord) -> str:
        # Format a copy so other handlers still see the real level name.
        record = logging.makeLogRecord(record.__dict__)
        record.levelname = self.LEVEL_EMOJIS.get(record.levelno, record.levelname)
        return super().format(record)


if TYPE_CHECKING:
    _ConsoleHandlerBase = logging.StreamHandler[TextIO]
else:
    _ConsoleHandlerBase = logging.StreamHandler


class _ConsoleHandler(_ConsoleHandlerBase):
    def emit(self, record: logging.LogRecord) -> None:
        # An in-process CLI can outlive a caller's redirected stderr.
        if self.stream is None or getattr(self.stream, "closed", False):
            stream = sys.stderr
            if stream is None or getattr(stream, "closed", False):
                return
            self.stream = stream
        super().emit(record)


def configure_logging(*, debug: bool = False, quiet: bool = False) -> None:
    handler = _ConsoleHandler()
    handler.setLevel(
        logging.DEBUG if debug else logging.ERROR if quiet else logging.INFO
    )
    handler.setFormatter(
        EmojiFormatter("[%(asctime)s] %(levelname)s: %(message)s", datefmt="%H:%M:%S")
    )
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)

    if debug:
        logging.getLogger().setLevel(logging.DEBUG)
    elif quiet:
        logging.getLogger().setLevel(logging.ERROR)


PARENT_MONITOR_INTERVAL_SECONDS = 2.0


def start_parent_monitor(parent_pid: int | None) -> Callable[[], None]:
    if not parent_pid:
        return lambda: None

    import threading

    from wgsextract_cli.core.process_registry import cleanup_processes

    stopped = threading.Event()

    def monitor_parent() -> None:
        while not stopped.is_set():
            if not _parent_process_is_alive(parent_pid):
                logging.warning(f"Parent process {parent_pid} disappeared, exiting...")
                cleanup_processes()
                os._exit(1)
            stopped.wait(PARENT_MONITOR_INTERVAL_SECONDS)

    monitor_thread = threading.Thread(target=monitor_parent, daemon=True)
    monitor_thread.start()

    def stop_monitor() -> None:
        stopped.set()
        monitor_thread.join()

    return stop_monitor

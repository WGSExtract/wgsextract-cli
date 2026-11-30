import logging
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from types import FrameType
from typing import TYPE_CHECKING, TextIO

from wgsextract_cli.core import stop

SIGNAL_EXPLANATIONS = {
    "SIGHUP": "terminal or parent session closed",
    "SIGINT": "interrupt from keyboard, usually Ctrl+C",
    "SIGQUIT": "quit from keyboard, usually Ctrl+\\",
    "SIGKILL": "force kill; cannot be caught or cleaned up",
    "SIGTERM": "normal termination request from kill or a process manager",
}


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


def install_signal_handlers() -> None:
    import signal

    stop.reset(installed=True)

    def signal_handler(signum: int, frame: FrameType | None) -> None:
        if stop.signum is None:
            stop.signum = signum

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
        stop.reset()


def start_parent_monitor(parent_pid: int | None) -> None:
    if not parent_pid:
        return

    import threading
    import time

    from wgsextract_cli.core.process_registry import cleanup_processes

    def monitor_parent() -> None:
        while True:
            if not _parent_process_is_alive(parent_pid):
                logging.warning(f"Parent process {parent_pid} disappeared, exiting...")
                cleanup_processes()
                os._exit(1)
            time.sleep(2)

    monitor_thread = threading.Thread(target=monitor_parent, daemon=True)
    monitor_thread.start()

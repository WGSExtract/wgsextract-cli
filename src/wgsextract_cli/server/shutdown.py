"""A shared shutdown deadline independent of job-storage locks and I/O."""

import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path


class ServerShutdown:
    def __init__(self, close: Callable[[], None]) -> None:
        self.requested = threading.Event()
        self._lock = threading.Lock()
        self._deadline: float | None = None
        self._closed = threading.Event()
        threading.Thread(
            target=self._close, args=(close,), name="server-job-shutdown", daemon=True
        ).start()

    def wait(self, timeout: float, directory: Path) -> bool:
        with self._lock:
            first = self._deadline is None
            if first:
                self._deadline = time.monotonic() + timeout
                self.requested.set()
            deadline = self._deadline
        assert deadline is not None
        closed = self._closed.wait(max(0, deadline - time.monotonic()))
        if first and not closed:
            logging.warning(
                "Server job shutdown timed out for %s. Pending record writes keep "
                "the directory locked until they finish or this process exits. "
                "On restart, unfinished records are marked interrupted.",
                directory,
            )
        return closed

    def _close(self, close: Callable[[], None]) -> None:
        self.requested.wait()
        close()
        self._closed.set()

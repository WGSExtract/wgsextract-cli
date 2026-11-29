"""A shared shutdown deadline independent of job-storage locks and I/O."""

import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path


class ServerShutdown:
    def __init__(self, close: Callable[[Callable[[], None] | None], None]) -> None:
        self.requested = threading.Event()
        self._lock = threading.Lock()
        self._deadline: float | None = None
        self._wait_for_clients: Callable[[], None] | None = None
        self._closed = threading.Event()
        threading.Thread(
            target=self._close, args=(close,), name="server-job-shutdown", daemon=True
        ).start()

    def wait(
        self,
        timeout: float,
        directory: Path,
        wait_for_clients: Callable[[], None] | None,
    ) -> None:
        with self._lock:
            first = self._deadline is None
            if first:
                self._deadline = time.monotonic() + timeout
                self._wait_for_clients = wait_for_clients
                self.requested.set()
            deadline = self._deadline
        assert deadline is not None
        closed = self._closed.wait(max(0, deadline - time.monotonic()))
        if first and not closed:
            logging.warning(
                "Server job shutdown timed out for %s. Outstanding work can keep "
                "the directory locked until it finishes or this process exits. "
                "On restart, unfinished records are marked interrupted.",
                directory,
            )

    def _close(self, close: Callable[[Callable[[], None] | None], None]) -> None:
        self.requested.wait()
        close(self._wait_for_clients)
        self._closed.set()

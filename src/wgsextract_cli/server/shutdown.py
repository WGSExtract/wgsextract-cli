"""A shared shutdown deadline independent of job-storage locks and I/O."""

import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path
from queue import SimpleQueue


class WorkspaceCleanup:
    """Release leases without blocking job state or the durable record writer."""

    _WORKERS = 2

    def __init__(self) -> None:
        self._tasks: SimpleQueue[Callable[[], None] | None] = SimpleQueue()
        started = 0
        try:
            for _ in range(self._WORKERS):
                threading.Thread(
                    target=self._run, name="server-workspace-cleanup", daemon=True
                ).start()
                started += 1
        except BaseException:
            for _ in range(started):
                self._tasks.put(None)
            raise

    def put(
        self, job_id: str, release: Callable[[], None], finished: Callable[[], None]
    ) -> None:
        def cleanup() -> None:
            try:
                release()
            except Exception:
                logging.warning(
                    "Could not release workspace lease for %s", job_id, exc_info=True
                )
            finally:
                finished()

        self._tasks.put(cleanup)

    def stop(self) -> None:
        for _ in range(self._WORKERS):
            self._tasks.put(None)

    def _run(self) -> None:
        for cleanup in iter(self._tasks.get, None):
            cleanup()


class ServerShutdown:
    def __init__(self, close: Callable[[Callable[[], None] | None], None]) -> None:
        self.requested = threading.Event()
        self._lock = threading.Lock()
        self._deadline: float | None = None
        self._warned = False
        self._wait_for_clients: Callable[[], None] | None = None
        self._closed = threading.Event()
        threading.Thread(
            target=self._close, args=(close,), name="server-job-shutdown", daemon=True
        ).start()

    def begin(
        self,
        timeout: float,
        wait_for_clients: Callable[[], None] | None,
    ) -> float:
        with self._lock:
            if self._deadline is None:
                self._deadline = time.monotonic() + timeout
                self._wait_for_clients = wait_for_clients
                self.requested.set()
            return self._deadline

    def wait(self, deadline: float, directory: Path) -> None:
        closed = self._closed.wait(max(0, deadline - time.monotonic()))
        if not closed:
            with self._lock:
                if self._warned:
                    return
                self._warned = True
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

"""Shutdown fallback for tools that leave their original POSIX session."""

from __future__ import annotations

import errno
import logging
import os
import threading
import time
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import psutil

_OWNER = "_WGSEXTRACT_PROCESS_OWNER"


class PosixProcessRun:
    """Keep ownership across fork, setsid, and reparenting, not just by PID."""

    def __init__(self) -> None:
        # A nested CLI must not erase the outer CLI's ownership of its tools.
        self._inherited = os.environ.get(_OWNER)
        self._tags: dict[object | None, str] = {}
        self._dirty: set[object | None] = set()
        self._state = threading.Condition()
        self._cleanup_lock = threading.Lock()
        self._closing = False
        self._launches = 0

    @contextmanager
    def launch_environment(
        self,
        scope: object | None,
        env: Mapping[str, str] | Mapping[bytes, bytes] | None,
    ) -> Iterator[dict[str | bytes, str | bytes]]:
        with self._state:
            if self._closing:
                raise InterruptedError(errno.EINTR, "Tool launch during shutdown")
            tag = self._tags.get(scope)
            if tag is None:
                tag = self._tags[scope] = uuid.uuid4().hex
            self._dirty.add(scope)
            self._launches += 1
        try:
            source = os.environ if env is None else env
            result: dict[str | bytes, str | bytes] = dict(source.items())
            result.pop(os.fsencode(_OWNER), None)
            result[_OWNER] = f"{self._inherited}:{tag}" if self._inherited else tag
            yield result
        finally:
            with self._state:
                # Scoped cancellation may have scanned before Popen returned.
                self._dirty.add(scope)
                self._launches -= 1
                if self._closing and not self._launches:
                    self._state.notify_all()

    def close_admission(self) -> None:
        with self._state:
            self._closing = True
            if not self._state.wait_for(lambda: not self._launches, timeout=2):
                logging.warning("Timed out waiting for subprocess launches to finish.")

    def cleanup(self, scope: object | None = None, *, rescan: bool = False) -> None:
        with self._cleanup_lock:
            with self._state:
                scopes = (
                    self._dirty.copy()
                    if scope is None
                    else self._dirty.intersection({scope})
                )
                if rescan:
                    # A refusing registration can arrive after the initial
                    # cancellation consumed this scope's dirty entry.
                    scopes = set(self._tags) if scope is None else {scope}
                self._dirty.difference_update(scopes)
                tags = {self._tags[item] for item in scopes if item in self._tags}
            if tags:
                self._terminate(tags)

    @staticmethod
    def _find(tags: set[str]) -> set[psutil.Process]:
        import psutil

        owned = set()
        for process in psutil.process_iter():
            if process.pid == os.getpid():
                continue
            # macOS can also raise SystemError while reading a process's
            # environment (for instance as it execs or exits).
            with suppress(psutil.Error, OSError, SystemError):
                lineage = process.environ().get(_OWNER, "").split(":")
                if not tags.isdisjoint(lineage) and process_is_live(process):
                    owned.add(process)
        return owned

    def _terminate(self, tags: set[str]) -> None:
        import psutil

        owned = self._find(tags)
        if not owned:
            # A launcher may have forked and exited since PID enumeration.
            owned = self._find(tags)
        for process in owned:
            with suppress(psutil.Error):
                process.terminate()
        deadline = time.monotonic() + 0.5
        while any(process_is_live(process) for process in owned):
            if time.monotonic() >= deadline:
                break
            time.sleep(0.01)

        # Rediscover any descendants left by a tool's signal handler. Never
        # waitpid here: these PIDs belong to init or to another Popen owner.
        if not owned:
            return
        deadline = time.monotonic() + 2
        while True:
            remaining = self._find(tags) or self._find(tags)
            if not remaining:
                return
            for process in remaining:
                with suppress(psutil.Error):
                    process.kill()
            if time.monotonic() >= deadline:
                logging.warning(
                    "Timed out stopping detached tools: %s",
                    ", ".join(str(process.pid) for process in remaining),
                )
                return
            time.sleep(0.05)


def process_is_live(process: psutil.Process) -> bool:
    import psutil

    try:
        return bool(process.is_running() and process.status() != psutil.STATUS_ZOMBIE)
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        return True

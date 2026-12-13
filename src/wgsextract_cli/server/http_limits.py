"""Bound accepted connections, input deadlines and stalled writes."""

from __future__ import annotations

import math
import socket
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer
from threading import BoundedSemaphore, Lock, Timer
from typing import Any

from wgsextract_cli.policy import load_default_policy

_HTTP_LIMITS = load_default_policy().limits.http
WRITE_TIMEOUT_SECONDS = float(_HTTP_LIMITS.write_timeout_seconds)
MAX_CONNECTIONS_LIMIT = _HTTP_LIMITS.max_connections_max
_DRAIN_CHUNK_BYTES = 8192


class LimitedHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        address: tuple[str, int],
        handler: type[BaseHTTPRequestHandler],
        *,
        max_connections: int,
        header_timeout_seconds: float,
    ) -> None:
        if not 1 <= max_connections <= MAX_CONNECTIONS_LIMIT:
            raise ValueError(
                f"server.max_connections must be between 1 and {MAX_CONNECTIONS_LIMIT}."
            )
        if not math.isfinite(header_timeout_seconds) or header_timeout_seconds <= 0:
            raise ValueError("server.header_timeout_seconds must be positive.")
        self.header_timeout_seconds = header_timeout_seconds
        self._connections = BoundedSemaphore(max_connections)
        super().__init__(address, handler)

    def server_bind(self) -> None:
        # HTTPServer.server_bind calls getfqdn; numeric listeners must not use DNS.
        TCPServer.server_bind(self)
        self.server_name = str(self.server_address[0])
        self.server_port = self.server_address[1]

    def process_request(
        self, request: socket.socket | tuple[bytes, socket.socket], client_address: Any
    ) -> None:
        if not self._connections.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._connections.release()
            self.shutdown_request(request)
            raise

    def process_request_thread(
        self, request: socket.socket | tuple[bytes, socket.socket], client_address: Any
    ) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._connections.release()


class LimitedHandler(BaseHTTPRequestHandler):
    server: LimitedHTTPServer
    response_started = False
    body_read = False

    def setup(self) -> None:
        super().setup()
        self._input_lock = Lock()
        self._input_generation = 0
        self._input_active = False
        self._input_expired = False
        self._input_timer: Timer | None = None

    def handle_one_request(self) -> None:
        self.response_started = False
        self.body_read = False
        self.connection.settimeout(None)
        self._start_input(self.server.header_timeout_seconds)
        try:
            super().handle_one_request()
        finally:
            self._finish_input()

    def read_body(self, length: int, *, timeout: float) -> bytes:
        self.body_read = True
        self.connection.settimeout(None)
        self._start_input(timeout)
        try:
            raw = self.rfile.read(length)
        finally:
            expired = self._finish_input()
        if expired:
            raise ConnectionAbortedError("Request body deadline expired.")
        return raw

    def drain_body(self, length: int, *, timeout: float) -> None:
        if self.body_read or length <= 0:
            return
        self.body_read = True
        try:
            self.wfile.flush()
            self.connection.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        try:
            previous_timeout = self.connection.gettimeout()
        except OSError:
            return
        remaining = length
        deadline = time.monotonic() + timeout
        try:
            while remaining > 0:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self.connection.settimeout(left)
                chunk = self.rfile.read1(min(remaining, _DRAIN_CHUNK_BYTES))
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass
        finally:
            try:
                self.connection.settimeout(previous_timeout)
            except OSError:
                pass

    def end_headers(self) -> None:
        self.connection.settimeout(WRITE_TIMEOUT_SECONDS)
        super().end_headers()

    def _start_input(self, timeout: float) -> None:
        with self._input_lock:
            self._input_generation += 1
            generation = self._input_generation
            self._input_active = True
            self._input_expired = False
            timer = Timer(timeout, self._expire_input, (generation,))
            timer.daemon = True
            self._input_timer = timer
        timer.start()

    def parse_request(self) -> bool:
        try:
            accepted = super().parse_request()
        finally:
            expired = self._finish_input()
        return accepted and not expired

    def _finish_input(self) -> bool:
        with self._input_lock:
            self._input_active = False
            timer, self._input_timer = self._input_timer, None
            expired = self._input_expired
        if timer is not None:
            timer.cancel()
        return expired

    def _expire_input(self, generation: int) -> None:
        with self._input_lock:
            if not self._input_active or self._input_generation != generation:
                return
            self._input_active = False
            self._input_expired = True
            self.close_connection = True
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

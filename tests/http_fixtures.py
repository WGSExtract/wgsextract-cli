"""HTTP socket-mode fixture kept out of tests/conftest.py to narrow test fan-out."""

from __future__ import annotations

import socket

import pytest


@pytest.fixture(params=["native", "windows-polling"])
def cancellable_socket_mode(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    if request.param == "windows-polling":
        from wgsextract_cli.core import cancellable_http

        shutdown = socket.socket.shutdown

        def delayed_shutdown(sock: socket.socket, how: int) -> None:
            if how != socket.SHUT_RDWR:
                shutdown(sock, how)

        monkeypatch.setattr(cancellable_http, "is_windows_host", lambda: True)
        # Winsock need not wake a thread blocked in a socket read on shutdown.
        monkeypatch.setattr(socket.socket, "shutdown", delayed_shutdown)

"""Offline network-blocking fixture extracted from test_1052_offline_defaults."""

from __future__ import annotations

import socket
from collections.abc import Iterator

import pytest


@pytest.fixture
def blocked_network(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[list[tuple[object, ...]]]:
    attempts: list[tuple[object, ...]] = []

    def refuse(*args: object, **kwargs: object) -> None:
        del kwargs
        attempts.append(args)
        raise AssertionError("#1052: a default command attempted a network connection")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    yield attempts
    assert not attempts, (
        "#1052: catching a connection error does not make a command offline"
    )

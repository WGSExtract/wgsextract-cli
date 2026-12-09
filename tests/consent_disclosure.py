"""Observe consent-sensitive Python I/O independently of the job's approval checks.

This does not trace native subprocesses, stat calls, or pre-opened descriptors.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.client import HTTPConnection, HTTPSConnection
from pathlib import Path
from typing import Any
from unittest.mock import patch

from wgsextract_cli.core.paths import is_cloud_offline_path


@dataclass
class ConsentAccess:
    opened_paths: set[Path] = field(default_factory=set)
    fetched_urls: set[str] = field(default_factory=set)

    def assert_disclosed(
        self, *, paths: Iterable[Path] = (), urls: Iterable[str] = ()
    ) -> None:
        extra_paths = self.opened_paths - {path.resolve() for path in paths}
        extra_urls = self.fetched_urls.difference(urls)
        assert not (extra_paths or extra_urls), (
            f"Undisclosed job access: paths={sorted(map(str, extra_paths))}, "
            f"urls={sorted(extra_urls)}"
        )


_active: ConsentAccess | None = None
_installed = False


def _audit_open(event: str, args: tuple[Any, ...]) -> None:
    if _active is None or event != "open" or not isinstance(args[0], (str, bytes)):
        return
    path = Path(os.fsdecode(args[0]))
    if is_cloud_offline_path(path):
        _active.opened_paths.add(path.resolve())


@contextmanager
def record_consent_access() -> Iterator[ConsentAccess]:
    """Record cloud-placeholder opens and HTTP requests, including redirects.

    HTTPConnection is below urllib's policy check, so a rejected redirect is
    not mistaken for a fetch. Worker tests use a dedicated process or run one
    in-process job at a time.
    """
    global _active, _installed
    assert _active is None, "Consent recording is process-wide"
    if not _installed:
        sys.addaudithook(_audit_open)
        _installed = True
    recorder = ConsentAccess()
    putrequest = HTTPConnection.putrequest

    def record_request(
        connection: HTTPConnection, method: str, target: str, **kwargs: Any
    ) -> None:
        putrequest(connection, method, target, **kwargs)
        if method == "CONNECT":
            return
        if target.startswith(("http://", "https://")):
            recorder.fetched_urls.add(target)
        else:
            tls = isinstance(connection, HTTPSConnection)
            host = connection._tunnel_host or connection.host
            port = (
                connection._tunnel_port if connection._tunnel_host else connection.port
            )
            host = f"[{host}]" if ":" in host else host
            authority = host if port == (443 if tls else 80) else f"{host}:{port}"
            recorder.fetched_urls.add(
                f"{'https' if tls else 'http'}://{authority}{target}"
            )

    _active = recorder
    try:
        with patch.object(HTTPConnection, "putrequest", record_request):
            yield recorder
    finally:
        _active = None

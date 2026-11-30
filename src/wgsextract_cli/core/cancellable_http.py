"""HTTP-only transport with a shared redirect policy and optional cancellation."""

from __future__ import annotations

import socket
import ssl
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from http.client import HTTPConnection, HTTPException, HTTPResponse, HTTPSConnection
from typing import Any, cast
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import (
    HTTPDefaultErrorHandler,
    HTTPErrorProcessor,
    HTTPHandler,
    HTTPRedirectHandler,
    HTTPSHandler,
    OpenerDirector,
    ProxyHandler,
    Request,
)

from wgsextract_cli.core.download_progress import CancelEvent, DownloadCancelled
from wgsextract_cli.core.execution_context import context_thread


def _origin(url: str) -> tuple[str, str, int]:
    try:
        parts = urlsplit(url)
        if parts.scheme in {"http", "https"} and parts.hostname:
            port = parts.port
            return (
                parts.scheme,
                parts.hostname,
                port if port is not None else (443 if parts.scheme == "https" else 80),
            )
    except ValueError:
        pass
    raise URLError("Expected a valid HTTP or HTTPS URL.")


class _RedirectPolicy(HTTPRedirectHandler):
    def __init__(self, *, allow_cross_origin: bool) -> None:
        self.allow_cross_origin = allow_cross_origin

    def redirect_request(
        self,
        req: Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> Request | None:
        try:
            source, target = _origin(req.full_url), _origin(newurl)
            if source[0] == "https" and target[0] != "https":
                raise URLError("Refusing an HTTPS redirect to unencrypted HTTP.")
            if source != target and not self.allow_cross_origin:
                raise URLError("Refusing a cross-origin redirect for this request.")
        except URLError:
            fp.close()
            raise

        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None:
            if req.get_method() == "HEAD":
                redirected.method = "HEAD"
            if source != target:
                for header in ("Authorization", "Cookie", "Proxy-authorization"):
                    redirected.remove_header(header)
        return redirected


def _opener(
    http: HTTPHandler, https: HTTPSHandler, *, allow_cross_origin: bool = True
) -> OpenerDirector:
    opener = OpenerDirector()
    for handler in (
        ProxyHandler(),
        http,
        https,
        HTTPDefaultErrorHandler(),
        _RedirectPolicy(allow_cross_origin=allow_cross_origin),
        HTTPErrorProcessor(),
    ):
        opener.add_handler(handler)
    return opener


def open_http(
    request: Request | str, timeout: float, *, allow_cross_origin: bool = True
) -> HTTPResponse:
    """Open HTTP(S) with a per-socket timeout and no credential forwarding."""
    _origin(request.full_url if isinstance(request, Request) else request)
    return cast(
        HTTPResponse,
        _opener(
            HTTPHandler(), HTTPSHandler(), allow_cross_origin=allow_cross_origin
        ).open(request, timeout=timeout),
    )


@contextmanager
def cancellable_http(
    request: Request | str, timeout: float, cancel: CancelEvent
) -> Iterator[HTTPResponse]:
    """Keep the live transport visible before urllib reads headers or the body."""
    _origin(request.full_url if isinstance(request, Request) else request)
    stopped = threading.Event()
    transport: socket.socket | None = None

    def interrupt() -> None:
        while not stopped.wait(0.1):
            sock = transport
            if cancel.is_set() and sock is not None:
                with suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)
                return

    def check() -> None:
        if cancel.is_set():
            raise DownloadCancelled("Download cancelled by user.")

    def watch(connection: HTTPConnection) -> None:
        nonlocal transport
        transport = connection.sock
        if cancel.is_set():
            connection.close()
            check()

    class HttpConnection(HTTPConnection):
        def connect(self) -> None:
            check()
            super().connect()
            watch(self)

    class HttpsConnection(HTTPSConnection):
        def connect(self) -> None:
            check()
            super().connect()
            watch(self)

    class HttpHandler(HTTPHandler):
        def http_open(self, req: Request) -> Any:
            return self.do_open(HttpConnection, req)

    class HttpsHandler(HTTPSHandler):
        _context: ssl.SSLContext | None

        def https_open(self, req: Request) -> Any:
            return self.do_open(HttpsConnection, req, context=self._context)

    check()
    thread = context_thread(target=interrupt, daemon=True)
    thread.start()
    try:
        with _opener(HttpHandler(), HttpsHandler()).open(
            request, timeout=timeout
        ) as response:
            check()
            yield response
    except (OSError, HTTPException):
        check()
        raise
    finally:
        stopped.set()
        thread.join()

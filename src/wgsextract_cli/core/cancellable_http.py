"""HTTP-only transport with a shared redirect policy and optional cancellation."""

from __future__ import annotations

import errno
import io
import ipaddress
import json
import re
import selectors
import socket
import ssl
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager, suppress
from http.client import HTTPConnection, HTTPException, HTTPResponse, HTTPSConnection
from typing import Any, cast
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import (
    BaseHandler,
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
from wgsextract_cli.core.errors import NetworkRestricted
from wgsextract_cli.core.execution_context import context_thread, current
from wgsextract_cli.core.runtime import is_windows_host

_POLL = 0.1
_ADDRESS_FALLBACK_DELAY = 0.25
_RESOLVE = """
import json, socket, sys
try:
    print(json.dumps(socket.getaddrinfo(sys.argv[1], sys.argv[2], type=socket.SOCK_STREAM)))
except OSError as error:
    sys.exit(str(error))
"""

_Address = tuple[int, int, int, str, tuple[Any, ...]]


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("HTTP connection timed out")
    return remaining


def _resolve(
    host: str, port: int, deadline: float, check: Callable[[], None]
) -> Sequence[_Address]:
    try:
        return socket.getaddrinfo(
            host, port, type=socket.SOCK_STREAM, flags=socket.AI_NUMERICHOST
        )
    except socket.gaierror:
        pass
    # The OS resolver has no portable cancellation or deadline. Isolate
    # just that call so cancellation can kill and reap it, even inside NSS.
    check()
    _remaining(deadline)
    with subprocess.Popen(
        [sys.executable, "-I", "-S", "-c", _RESOLVE, host, str(port)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as resolver:
        try:
            while True:
                check()
                try:
                    output, error = resolver.communicate(
                        timeout=min(_POLL, _remaining(deadline))
                    )
                    break
                except subprocess.TimeoutExpired:
                    continue
        finally:
            if resolver.poll() is None:
                resolver.kill()
                resolver.communicate()
    if resolver.returncode:
        raise socket.gaierror(error.decode(errors="replace").strip())
    return [
        (family, kind, proto, name, tuple(address))
        for family, kind, proto, name, address in json.loads(output)
    ]


def _connect(
    host: str, port: int, deadline: float, check: Callable[[], None]
) -> socket.socket:
    addresses = list(_resolve(host, port, deadline, check))
    # Prefer the OS ordering, but give the other address family the next slot.
    for i, address in enumerate(addresses[1:], 1):
        if address[0] != addresses[0][0]:
            addresses.insert(1, addresses.pop(i))
            break
    candidates = iter(addresses)
    candidate = next(candidates, None)
    next_attempt = time.monotonic()
    pending: set[socket.socket] = set()
    error: OSError = OSError("No address found for HTTP connection")
    try:
        with selectors.DefaultSelector() as selector:
            while candidate is not None or pending:
                check()
                remaining = _remaining(deadline)
                now = time.monotonic()
                if candidate is not None and (not pending or now >= next_attempt):
                    try:
                        sock, connected = _start_connection(candidate)
                    except OSError as exc:
                        error = exc
                    else:
                        if connected:
                            return sock
                        pending.add(sock)
                        selector.register(sock, selectors.EVENT_WRITE)
                    candidate = next(candidates, None)
                    next_attempt = now + _ADDRESS_FALLBACK_DELAY
                    continue
                wait = min(_POLL, remaining)
                if candidate is not None:
                    wait = min(wait, next_attempt - now)
                for key, _ in selector.select(wait):
                    sock = cast(socket.socket, key.fileobj)
                    code = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                    selector.unregister(sock)
                    pending.remove(sock)
                    if not code:
                        return sock
                    sock.close()
                    error = OSError(code, "HTTP connection failed")
            raise error
    finally:
        for sock in pending:
            sock.close()


def _start_connection(candidate: _Address) -> tuple[socket.socket, bool]:
    family, kind, proto, _, address = candidate
    sock = socket.socket(family, kind, proto)
    try:
        sock.setblocking(False)
        code = sock.connect_ex(address)
        if code in (0, errno.EISCONN):
            return sock, True
        if code in (
            errno.EINPROGRESS,
            errno.EWOULDBLOCK,
            errno.EALREADY,
            errno.EINTR,
            getattr(errno, "WSAEWOULDBLOCK", 10035),
            getattr(errno, "WSAEINPROGRESS", 10036),
        ):
            return sock, False
        raise OSError(code, "HTTP connection failed")
    except BaseException:
        sock.close()
        raise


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


class RedirectRefused(URLError):
    """The redirect policy refused a target; retrying the request cannot succeed."""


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
        except URLError as refused:
            fp.close()
            raise RedirectRefused(refused.reason) from None

        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None:
            fp.close()  # urllib need not drain a redirect body before reconnecting.
            if req.get_method() == "HEAD":
                redirected.method = "HEAD"
            if source != target:
                for header in ("Authorization", "Cookie", "Proxy-authorization"):
                    redirected.remove_header(header)
        return redirected


_SAFE_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.-]*$")
_SAFE_HOSTNAME_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*\.?$"
)


def _safe_origin(url: str) -> str:
    """Return ``scheme://host[:port]`` with no userinfo, path, or query."""
    try:
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        hostname = (parts.hostname or "").lower()
        if (
            not _SAFE_SCHEME_RE.fullmatch(scheme)
            or not hostname
            or "%" in hostname
            or parts.username is not None
            or parts.password is not None
        ):
            return "<invalid-url>"
        try:
            addr = ipaddress.ip_address(hostname)
            host = f"[{addr.compressed}]" if addr.version == 6 else addr.compressed
            expected_raw_host = f"[{hostname}]" if addr.version == 6 else hostname
        except ValueError:
            if len(hostname) > 253 or not _SAFE_HOSTNAME_RE.fullmatch(hostname):
                return "<invalid-url>"
            host = hostname
            expected_raw_host = hostname
        port = f":{parts.port}" if parts.port is not None else ""
        if parts.netloc.lower() != f"{expected_raw_host}{port}":
            return "<invalid-url>"
        return f"{scheme}://{host}{port}"
    except ValueError:
        return "<invalid-url>"


class _PublicDownloadPolicy(BaseHandler):
    def http_request(self, request: Request) -> Request:
        parts = urlsplit(request.full_url)
        if parts.username is not None or parts.password is not None:
            raise NetworkRestricted(
                "This request with embedded URL credentials is outside the "
                "approved public download."
            )
        origin = f"{parts.scheme}://{parts.netloc.lower()}"
        if origin not in (current().public_http_origins or ()):
            raise NetworkRestricted(
                f"This request to {_safe_origin(request.full_url)} is outside "
                "the approved public download."
            )
        method = request.get_method()
        if method not in {"GET", "HEAD"}:
            raise NetworkRestricted(
                f"This {method} request is outside the approved public "
                "download; only GET and HEAD are allowed."
            )
        if request.data is not None:
            raise NetworkRestricted(
                "This request with a body is outside the approved public download."
            )
        if any(
            request.has_header(key)
            for key in ("Authorization", "Proxy-authorization", "Cookie")
        ):
            raise NetworkRestricted(
                "This request with authentication or cookie headers is outside "
                "the approved public download."
            )
        return request

    https_request = http_request


def _opener(
    http: HTTPHandler, https: HTTPSHandler, *, allow_cross_origin: bool = True
) -> OpenerDirector:
    opener = OpenerDirector()
    scoped = current().public_http_origins is not None
    if scoped:
        opener.add_handler(_PublicDownloadPolicy())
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
    """Open HTTP(S) with bounded connection setup and per-socket reads."""
    _origin(request.full_url if isinstance(request, Request) else request)
    http, https = _bounded_connections(timeout, lambda: None, lambda sock: None)
    try:
        return cast(
            HTTPResponse,
            _transport_opener(http, https, allow_cross_origin=allow_cross_origin).open(
                request, timeout=timeout
            ),
        )
    except HTTPError as error:
        error.close()
        raise


@contextmanager
def http_response(
    request: Request | str,
    timeout: float,
    *,
    cancel: CancelEvent | None = None,
    allow_cross_origin: bool = True,
    total_timeout: float | None = None,
) -> Iterator[HTTPResponse]:
    """Open a response with optional cancellation and a whole-request timeout."""
    token = current().cancel
    event = token if cancel is None else cancel
    opened = (
        cancellable_http(
            request,
            timeout,
            event,
            allow_cross_origin=allow_cross_origin,
            total_timeout=total_timeout,
        )
        if event is not None or total_timeout is not None
        else open_http(request, timeout, allow_cross_origin=allow_cross_origin)
    )
    try:
        with opened as response:
            yield response
    except DownloadCancelled:
        if token is not None:
            token.raise_if_cancelled()
        raise


@contextmanager
def _watched_socket(
    cancel: CancelEvent | None, deadline: float | None = None
) -> Iterator[tuple[Callable[[], None], Callable[[socket.socket], None]]]:
    stopped = threading.Event()
    transport_lock = threading.Lock()
    transport: socket.socket | None = None

    def interrupt() -> None:
        assert cancel is not None
        while not stopped.wait(_POLL):
            if cancel.is_set():
                with transport_lock:
                    if transport is not None:
                        with suppress(OSError):
                            # SSLSocket.shutdown would clear the live TLS state.
                            socket.socket.shutdown(transport, socket.SHUT_RDWR)
                return

    def check() -> None:
        if cancel is not None and cancel.is_set():
            raise DownloadCancelled("Download cancelled by user.")
        if deadline is not None:
            _remaining(deadline)

    def watch(sock: socket.socket) -> None:
        nonlocal transport
        with transport_lock:
            transport = sock
            check()

    check()
    if cancel is None:
        yield check, watch
        return
    thread = context_thread(target=interrupt, daemon=True)
    thread.start()
    try:
        yield check, watch
    finally:
        stopped.set()
        thread.join()


class _PollingReader(io.RawIOBase):
    """Keep urllib's buffered reader usable while polling a socket for interrupts."""

    def __init__(self, sock: socket.socket, check: Callable[[], None]) -> None:
        self.sock = sock
        self.check = check
        self.handle = sock.makefile("rb", buffering=0)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        timeout = self.sock.gettimeout()
        assert timeout is not None
        deadline = time.monotonic() + timeout
        try:
            while True:
                self.check()
                self.sock.settimeout(min(_POLL, _remaining(deadline)))
                try:
                    return self.sock.recv_into(buffer)
                except TimeoutError:
                    continue
        finally:
            self.sock.settimeout(timeout)

    def close(self) -> None:
        try:
            super().close()
        finally:
            self.handle.close()


class _PollingSocket:
    def __init__(self, sock: socket.socket, check: Callable[[], None]) -> None:
        self.sock = sock
        self.check = check

    def __getattr__(self, name: str) -> Any:
        return getattr(self.sock, name)

    def makefile(self, mode: str) -> io.BufferedReader:
        assert mode == "rb"
        return io.BufferedReader(_PollingReader(self.sock, self.check))


def _bounded_connections(
    timeout: float,
    check: Callable[[], None],
    watch: Callable[[socket.socket], None],
    *,
    cancellable: bool = False,
    total_deadline: float | None = None,
) -> tuple[type[HTTPConnection], type[HTTPSConnection]]:
    poll_reads = total_deadline is not None or (cancellable and is_windows_host())

    def socket_timeout() -> float:
        return (
            timeout
            if total_deadline is None
            else min(timeout, _remaining(total_deadline))
        )

    def response_socket(sock: socket.socket) -> socket.socket:
        return cast(socket.socket, _PollingSocket(sock, check)) if poll_reads else sock

    def connect(connection: HTTPConnection) -> tuple[socket.socket, float]:
        check()
        deadline = time.monotonic() + timeout
        if total_deadline is not None:
            deadline = min(deadline, total_deadline)
        sock = _connect(connection.host, connection.port, deadline, check)
        connection.sock = sock
        sock.settimeout(_remaining(deadline))
        watch(sock)
        # Match HTTPConnection.connect's proxy CONNECT and socket setup.
        with suppress(OSError):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        if connection._tunnel_host:  # type: ignore[attr-defined]

            def tunnel_check() -> None:
                check()
                _remaining(deadline)

            connection.sock = cast(socket.socket, _PollingSocket(sock, tunnel_check))
            connection._tunnel()  # type: ignore[attr-defined]
        return sock, deadline

    class HttpConnection(HTTPConnection):
        def connect(self) -> None:
            sock, _ = connect(self)
            sock.settimeout(socket_timeout())
            self.sock = response_socket(sock)

    class HttpsConnection(HTTPSConnection):
        _context: ssl.SSLContext
        _tunnel_host: str | None

        def connect(self) -> None:
            sock, deadline = connect(self)
            tls = self._context.wrap_socket(
                sock,
                server_hostname=self._tunnel_host or self.host,
                do_handshake_on_connect=False,
            )
            self.sock = tls
            watch(tls)
            while True:
                check()
                remaining = _remaining(deadline)
                tls.settimeout(min(_POLL, remaining) if poll_reads else remaining)
                try:
                    tls.do_handshake()
                    break
                except TimeoutError:
                    if not poll_reads:
                        raise
            tls.settimeout(socket_timeout())
            self.sock = response_socket(tls)

    return HttpConnection, HttpsConnection


class _DirectConnection:
    """Keep at most one fully consumed, direct connection per range worker."""

    def __init__(self) -> None:
        self.connection: HTTPConnection | None = None
        self.origin: tuple[str, str, int] | None = None
        self.idle = False

    def close(self) -> None:
        if self.connection is not None:
            self.connection.close()
            self.connection = None
        self.idle = False

    def request(
        self, factory: type[HTTPConnection], req: Request, **kwargs: Any
    ) -> HTTPResponse:
        origin = _origin(req.full_url)
        if not self.idle or origin != self.origin:
            self.close()
        if self.connection is None:
            self.connection = factory(req.host, timeout=req.timeout, **kwargs)
            self.origin = origin
        self.idle = False
        try:
            self.connection.request(
                req.get_method(),
                req.selector,
                body=req.data,
                headers={name.title(): value for name, value in req.header_items()},
            )
            reply: Any = self.connection.getresponse()
        except OSError as error:
            raise URLError(error) from error
        reply.url = req.full_url
        reply.msg = reply.reason  # urllib's error processors expect a reason string.
        return cast(HTTPResponse, reply)


def _transport_opener(
    http: type[HTTPConnection],
    https: type[HTTPSConnection],
    pool: _DirectConnection | None = None,
    *,
    allow_cross_origin: bool = True,
) -> OpenerDirector:
    class HttpHandler(HTTPHandler):
        def http_open(self, req: Request) -> Any:
            if pool is not None:
                if not req.has_proxy():
                    return pool.request(http, req)
                pool.close()
            return self.do_open(http, req)

    class HttpsHandler(HTTPSHandler):
        _context: ssl.SSLContext | None

        def https_open(self, req: Request) -> Any:
            if pool is not None:
                if not req.has_proxy() and not getattr(req, "_tunnel_host", None):
                    return pool.request(https, req, context=self._context)
                pool.close()
            return self.do_open(https, req, context=self._context)

    return _opener(HttpHandler(), HttpsHandler(), allow_cross_origin=allow_cross_origin)


@contextmanager
def _response(
    opener: OpenerDirector,
    request: Request | str,
    timeout: float,
    check: Callable[[], None],
    pool: _DirectConnection | None = None,
) -> Iterator[HTTPResponse]:
    _origin(request.full_url if isinstance(request, Request) else request)
    reusable = False
    try:
        check()
        with opener.open(request, timeout=timeout) as response:
            check()
            yield response
            check()
            reusable = response.isclosed() and not response.will_close
    except (OSError, HTTPException) as error:
        if isinstance(error, HTTPError):
            error.close()
        check()
        raise
    finally:
        if pool is not None:
            if reusable:
                pool.idle = True
            else:
                pool.close()


@contextmanager
def cancellable_http(
    request: Request | str,
    timeout: float,
    cancel: CancelEvent | None,
    *,
    allow_cross_origin: bool = True,
    total_timeout: float | None = None,
) -> Iterator[HTTPResponse]:
    """Keep the live transport visible before urllib reads headers or the body."""
    deadline = None if total_timeout is None else time.monotonic() + total_timeout
    with _watched_socket(cancel, deadline) as (check, watch):
        http, https = _bounded_connections(
            timeout,
            check,
            watch,
            cancellable=cancel is not None,
            total_deadline=deadline,
        )
        opener = _transport_opener(http, https, allow_cross_origin=allow_cross_origin)
        with _response(opener, request, timeout, check) as response:
            yield response


HttpRead = Callable[[Request], AbstractContextManager[HTTPResponse]]


@contextmanager
def http_session(
    timeout: float, cancel: CancelEvent | None = None
) -> Iterator[HttpRead]:
    """Open requests on one worker, reusing only fully consumed direct responses."""
    token = current().cancel
    event = token if cancel is None else cancel
    pool = _DirectConnection()
    with _watched_socket(event) as (check, watch):
        http, https = _bounded_connections(
            timeout, check, watch, cancellable=event is not None
        )
        opener = _transport_opener(http, https, pool)

        @contextmanager
        def read(request: Request) -> Iterator[HTTPResponse]:
            try:
                with _response(opener, request, timeout, check, pool) as response:
                    yield response
            except DownloadCancelled:
                if token is not None:
                    token.raise_if_cancelled()
                raise

        try:
            yield read
        finally:
            pool.close()

"""Verify the download redirect policy against loopback servers."""

import errno
import io
import selectors
import socket
import ssl
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from email.message import Message
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPSHandler, Request
from urllib.response import addinfourl

import pytest

from tests.http_fixtures import cancellable_socket_mode as cancellable_socket_mode
from tests.http_server import serving
from wgsextract_cli.core import execution_context
from wgsextract_cli.core.cancellable_http import (
    cancellable_http,
    http_response,
    http_session,
    open_http,
)
from wgsextract_cli.core.download_progress import DownloadCancelled
from wgsextract_cli.core.network_policy import NetworkRestricted
from wgsextract_cli.core.ref_library.downloads import download_file


@pytest.mark.parametrize("cancellable", [False, True])
def test_1712_cross_origin_redirect_keeps_ranges_but_not_credentials(cancellable):
    with serving() as source, serving(b"0123456789extra") as target:
        source.redirects["file.bin"] = source.url_for("same-origin")
        source.redirects["same-origin"] = target.url
        request = Request(
            source.url_for("file.bin"),
            headers={
                "Authorization": "Bearer test-token",
                "Cookie": "test-cookie=1",
                "Range": "bytes=0-9",
            },
        )
        response_cm = (
            cancellable_http(request, timeout=5, cancel=threading.Event())
            if cancellable
            else open_http(request, timeout=5)
        )
        with response_cm as response:
            assert response.read() == b"0123456789"

        assert source.raw_requests[-1][2]["Authorization"] == "Bearer test-token"
        received = {
            key.lower(): value for key, value in target.raw_requests[-1][2].items()
        }
        assert "authorization" not in received
        assert "cookie" not in received


def test_1712_release_metadata_does_not_follow_cross_origin_redirect():
    with serving() as source, serving(b'{"assets": []}') as target:
        source.redirects["file.bin"] = target.url
        with pytest.raises(URLError, match="cross-origin"):
            open_http(source.url_for("file.bin"), timeout=5, allow_cross_origin=False)
        assert not target.requests


def test_1712_download_rejects_non_http_redirect(tmp_path):
    with serving(b"unexpected response") as source:
        source.redirects["file.bin"] = source.url.replace("http://", "ftp://", 1)
        dest = tmp_path / "asset"
        assert not download_file(source.url_for("file.bin"), str(dest), use_cache=False)
        assert not dest.exists()
        # A refused redirect is permanent: one request, no backoff retries.
        assert source.get_paths == ["file.bin"]


def _read(url: str, cancel: threading.Event) -> bytes:
    with cancellable_http(url, timeout=5, cancel=cancel) as response:
        return response.read()


@pytest.mark.parametrize("cancellable", [False, True])
def test_1741_http_resolves_and_reads_a_loopback_hostname(cancellable, monkeypatch):
    monkeypatch.setenv("no_proxy", "localhost")
    with serving(b"fixture") as server:
        url = server.url_for("file.bin").replace("127.0.0.1", "localhost")
        if cancellable:
            data = _read(url, threading.Event())
        else:
            with open_http(url, timeout=5) as response:
                data = response.read()
        assert data == b"fixture"
        assert server.get_paths == ["file.bin"]


def test_1741_slow_response_survives_socket_polling(cancellable_socket_mode):
    with serving(b"fixture") as server:
        server.delays["file.bin"] = 0.3
        assert _read(server.url_for("file.bin"), threading.Event()) == b"fixture"


@pytest.mark.parametrize("connection_delay", [0, 0.4])
def test_1741_checksum_request_deadline_stops_a_trickling_body(
    monkeypatch, connection_delay
):
    resolve = socket.getaddrinfo

    def delayed_resolve(*args, **kwargs):
        time.sleep(connection_delay)
        return resolve(*args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", delayed_resolve)
    monotonic = time.monotonic
    body_started = None

    def body_clock():
        # Connection/resolver startup is not the phase under test. Start the
        # unchanged 0.3 s budget only after the client reads the first body byte.
        return 0.0 if body_started is None else monotonic() - body_started

    monkeypatch.setattr(time, "monotonic", body_clock)
    stop = threading.Event()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(4)
        url = f"http://127.0.0.1:{listener.getsockname()[1]}/CHECKSUMS"

        def serve() -> None:
            # Close even if accept times out, so a late client cannot connect
            # to an unattended listener while its body clock is still frozen.
            with listener:
                peer, _ = listener.accept()
                with peer, suppress(BrokenPipeError, ConnectionResetError):
                    peer.settimeout(4)
                    peer.recv(4096)
                    peer.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 1000000\r\n\r\n")
                    send_deadline = monotonic() + 4
                    while not stop.wait(0.05):
                        # A late first read must still see a trickling body, but
                        # a broken client deadline must not leave this loop alive.
                        remaining = send_deadline - monotonic()
                        if remaining <= 0:
                            raise TimeoutError(
                                "Trickling server exceeded its send limit"
                            )
                        peer.settimeout(remaining)
                        peer.sendall(b"x")

        with ThreadPoolExecutor(max_workers=1) as pool:
            server = pool.submit(serve)
            try:
                with (
                    pytest.raises(TimeoutError),
                    http_response(url, timeout=4, total_timeout=0.3) as response,
                ):
                    assert response.read(1) == b"x"
                    body_started = monotonic()
                    response.read()
                    pytest.fail("The total deadline did not interrupt the body read")
                assert body_started is not None
            finally:
                stop.set()
                server.result(timeout=5)


def test_1741_cancel_during_dns_reaps_resolver(monkeypatch):
    resolve_started = threading.Event()
    real_popen = subprocess.Popen
    resolvers = []

    def blocked_resolver(*args, **kwargs):
        process = real_popen(
            [sys.executable, "-c", "import time; time.sleep(10)"], **kwargs
        )
        resolvers.append(process)
        resolve_started.set()
        return process

    monkeypatch.setattr(
        "wgsextract_cli.core.cancellable_http.subprocess.Popen", blocked_resolver
    )
    cancel = threading.Event()
    with serving(b"fixture") as server, ThreadPoolExecutor(max_workers=1) as threads:
        read = threads.submit(
            _read, server.url.replace("127.0.0.1", "localhost"), cancel
        )
        assert resolve_started.wait(3)
        cancel.set()
        with pytest.raises(DownloadCancelled):
            read.result(timeout=2)
        assert resolvers[0].poll() is not None
        assert not server.requests


def test_1741_cancel_during_tls_handshake_closes_socket(cancellable_socket_mode):
    cancel = threading.Event()
    with serving() as server, socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(4)
        port = listener.getsockname()[1]
        # A raw TLS peer accepts the ClientHello but stalls before its reply.
        url = f"https://127.0.0.1:{port}{server.prefix}file.bin"
        with ThreadPoolExecutor(max_workers=1) as threads:
            read = threads.submit(_read, url, cancel)
            with listener.accept()[0] as peer:
                peer.settimeout(2)
                assert peer.recv(4096).startswith(b"\x16")
                cancel.set()
                with pytest.raises(DownloadCancelled):
                    read.result(timeout=2)
                with suppress(ConnectionResetError):
                    while peer.recv(4096):
                        pass


def test_1741_cancel_immediately_before_tls_handshake(monkeypatch):
    cancel, started, release = threading.Event(), threading.Event(), threading.Event()
    handshake = ssl.SSLSocket.do_handshake

    def paused_handshake(sock, *args, **kwargs):
        started.set()
        assert release.wait(5)
        return handshake(sock, *args, **kwargs)

    monkeypatch.setattr(ssl.SSLSocket, "do_handshake", paused_handshake)
    with serving() as server, socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(4)
        port = listener.getsockname()[1]
        url = f"https://127.0.0.1:{port}{server.prefix}file.bin"
        with ThreadPoolExecutor(max_workers=1) as threads:
            read = threads.submit(_read, url, cancel)
            try:
                with listener.accept()[0] as peer:
                    peer.settimeout(3)
                    assert started.wait(3)
                    cancel.set()
                    assert peer.recv(1) == b""
                    release.set()
                    with pytest.raises(DownloadCancelled):
                        read.result(timeout=2)
            finally:
                release.set()


def test_1741_cancel_during_tcp_connect_closes_socket(monkeypatch):
    waiting = threading.Event()
    sockets = []

    def pending(sock, address):
        sockets.append(sock)
        return errno.EINPROGRESS

    class StalledSelector(selectors.DefaultSelector):
        def select(self, timeout=None):
            waiting.set()
            time.sleep(timeout)
            return []

    monkeypatch.setattr(socket.socket, "connect_ex", pending)
    monkeypatch.setattr(selectors, "DefaultSelector", StalledSelector)
    cancel = threading.Event()
    with serving() as server, ThreadPoolExecutor(max_workers=1) as threads:
        read = threads.submit(_read, server.url, cancel)
        assert waiting.wait(3)
        cancel.set()
        with pytest.raises(DownloadCancelled):
            read.result(timeout=2)
        assert sockets[0].fileno() == -1
        assert not server.requests


@pytest.mark.parametrize("ipv6", ["unavailable", "stalled"])
def test_1741_dual_stack_input_falls_back_to_reachable_ipv4(monkeypatch, ipv6):
    resolve = socket.getaddrinfo

    def dual_stack(host, port, *args, **kwargs):
        return [
            (socket.AF_INET6, socket.SOCK_STREAM, 0, "", ("::1", port, 0, 0)),
            *resolve(host, port, *args, **kwargs),
        ]

    class DualStackSocket(socket.socket):
        def __init__(self, family=socket.AF_INET, *args, **kwargs):
            if family == socket.AF_INET6 and ipv6 == "unavailable":
                raise OSError(errno.EAFNOSUPPORT, "IPv6 unavailable")
            super().__init__(family, *args, **kwargs)

        def connect_ex(self, address):
            if self.family == socket.AF_INET6:
                return errno.EINPROGRESS
            return super().connect_ex(address)

    class IPv4ReadySelector(selectors.DefaultSelector):
        def register(self, fileobj, events, data=None):
            if fileobj.family == socket.AF_INET:
                return super().register(fileobj, events, data)
            return None

        def select(self, timeout=None):
            if not self.get_map():
                time.sleep(timeout)
                return []
            return super().select(timeout)

    with serving(b"fixture") as server:
        monkeypatch.setattr(socket, "getaddrinfo", dual_stack)
        monkeypatch.setattr(socket, "socket", DualStackSocket)
        monkeypatch.setattr(selectors, "DefaultSelector", IPv4ReadySelector)
        assert _read(server.url, threading.Event()) == b"fixture"


def test_1741_range_session_reuses_consumed_response_but_discards_unread_body():
    with serving(b"0123456789") as server:
        server.keep_alive = True
        with http_session(timeout=5, cancel=threading.Event()) as read:
            for expected, span in [(b"01", "0-1"), (b"23", "2-3")]:
                with read(
                    Request(server.url, headers={"Range": f"bytes={span}"})
                ) as response:
                    assert response.read() == expected
            with read(Request(server.url, headers={"Range": "bytes=4-5"})) as response:
                assert response.read(1) == b"4"
            with read(Request(server.url, headers={"Range": "bytes=6-7"})) as response:
                assert response.read() == b"67"
        assert server.client_ports[:3] == [server.client_ports[0]] * 3
        assert server.client_ports[3] != server.client_ports[0]


def _server_origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def test_public_download_policy_allows_approved_redirect_and_names_blocked_origin():
    with (
        serving() as source,
        serving(b"approved-bytes") as approved,
        serving(b"blocked-bytes") as blocked,
    ):
        source_origin = _server_origin(source.url)
        approved_origin = _server_origin(approved.url)
        blocked_origin = _server_origin(blocked.url)
        source.redirects["ok.bin"] = approved.url_for("asset.bin")
        source.redirects["bad.bin"] = (
            f"{blocked.url_for('secret/path.bin')}"
            "?X-Amz-Signature=super-secret-sig&token=private#secret-frag"
        )

        with execution_context.bound(
            public_http_origins=frozenset({source_origin, approved_origin})
        ):
            with open_http(source.url_for("ok.bin"), timeout=5) as response:
                assert response.read() == b"approved-bytes"

            with pytest.raises(NetworkRestricted) as refused:
                open_http(source.url_for("bad.bin"), timeout=5)
            assert str(refused.value) == (
                f"This request to {blocked_origin} is outside the approved "
                "public download."
            )
            assert not blocked.requests

            with pytest.raises(NetworkRestricted) as malformed:
                open_http(
                    "https://alice%3Aprivate%40blocked.example/secret?token=x#frag",
                    timeout=5,
                )
            assert str(malformed.value) == (
                "This request to <invalid-url> is outside the approved public download."
            )

            with pytest.raises(NetworkRestricted) as scoped_ipv6:
                open_http("https://[fe80::1%private:note]/path", timeout=5)
            assert str(scoped_ipv6.value) == (
                "This request to <invalid-url> is outside the approved public download."
            )

            with pytest.raises(NetworkRestricted) as ipv6_refused:
                open_http("https://[::1]:8443/path?secret=1#frag", timeout=5)
            assert str(ipv6_refused.value) == (
                "This request to https://[::1]:8443 is outside the approved "
                "public download."
            )


@pytest.mark.parametrize(
    ("request_factory", "expected_fragment", "forbidden"),
    [
        (
            lambda url: Request(url, method="POST"),
            "POST request is outside the approved public download",
            (),
        ),
        (
            lambda url: Request(url, data=b"body", method="GET"),
            "request with a body is outside the approved public download",
            (),
        ),
        (
            lambda url: Request(url, headers={"Authorization": "Bearer secret"}),
            "authentication or cookie headers is outside the approved public download",
            ("Bearer", "secret"),
        ),
        (
            lambda url: Request(url, headers={"Cookie": "session_token=secret"}),
            "authentication or cookie headers is outside the approved public download",
            ("session_token", "secret"),
        ),
        (
            lambda url: Request(url.replace("http://", "http://alice:s3cret@", 1)),
            "embedded URL credentials is outside the approved public download",
            ("alice", "s3cret"),
        ),
    ],
)
def test_public_download_policy_explains_non_origin_refusals(
    request_factory, expected_fragment, forbidden
):
    with serving(b"data") as server:
        origin = _server_origin(server.url)
        with execution_context.bound(public_http_origins=frozenset({origin})):
            with pytest.raises(NetworkRestricted) as refused:
                open_http(request_factory(server.url_for("file.bin")), timeout=5)
        message = str(refused.value)
        assert expected_fragment in message
        for token in forbidden:
            assert token not in message
        assert not server.requests


def test_aadr_public_download_follows_dataverse_303_to_s3_and_blocks_unrelated(
    tmp_path, monkeypatch
):
    from wgsextract_cli.core.aadr_resources import AADR_2M_URL
    from wgsextract_cli.server.job_rerun_plan import public_download_plan
    from wgsextract_cli.server.operation_specs import find_spec
    from wgsextract_cli.server.path_guard import PathGuard, params_from_json

    library = tmp_path / "reference"
    library.mkdir()
    params = params_from_json(
        find_spec("data/get"), {"dataset": "aadr", "ref": str(library)}
    )
    plan = public_download_plan(params, PathGuard([library]))
    origins = set(plan["origins"])
    assert {
        "https://github.com",
        "https://release-assets.githubusercontent.com",
    } <= origins

    s3_url = (
        "https://release-assets.githubusercontent.com/github-production-release-asset/aadr"
        "?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Signature=signed123"
    )
    evil_url = "https://unapproved.example/leak/data?X-Amz-Signature=secret456"
    seen: list[str] = []
    redirect_target = s3_url

    class _ResponseBody(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            return b"" if self.closed else super().read(size)

    def fake_do_open(_self, _http_class, req: Request, **_kwargs):
        seen.append(req.full_url)
        headers = Message()
        if req.full_url == AADR_2M_URL:
            headers["Location"] = redirect_target
            reply = addinfourl(_ResponseBody(b""), headers, req.full_url, code=303)
            reply.msg = "See Other"  # type: ignore[attr-defined]
            return reply
        reply = addinfourl(
            _ResponseBody(b"aadr-snp-payload"), headers, req.full_url, code=200
        )
        reply.msg = "OK"  # type: ignore[attr-defined]
        return reply

    monkeypatch.setattr(HTTPSHandler, "do_open", fake_do_open)

    with execution_context.bound(public_http_origins=frozenset(plan["origins"])):
        with open_http(AADR_2M_URL, timeout=5) as response:
            assert response.read() == b"aadr-snp-payload"
        assert seen == [AADR_2M_URL, s3_url]

        seen.clear()
        redirect_target = evil_url
        with pytest.raises(NetworkRestricted) as refused:
            open_http(AADR_2M_URL, timeout=5)
        message = str(refused.value)
        assert message == (
            "This request to https://unapproved.example is outside "
            "the approved public download."
        )
        assert "secret456" not in message
        assert "/leak/data" not in message
        assert seen == [AADR_2M_URL]

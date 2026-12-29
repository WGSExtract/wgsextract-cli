"""Unit and local-HTTP integration tests for scripts/dev_annotate_proxy.py."""

from __future__ import annotations

import gzip
import http.client
import http.server
import json
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

import pytest

from scripts import dev_annotate_proxy as proxy


def _completed(
    returncode: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=["fake"], returncode=returncode, stdout=stdout, stderr=stderr
    )


class _UpstreamState:
    def __init__(self) -> None:
        self.request_count = 0
        self.last_headers: dict[str, str] = {}
        self.last_raw_headers: list[tuple[str, str]] = []
        self.last_body: bytes = b""
        self.sse_release = threading.Event()


def _make_upstream_handler(
    state: _UpstreamState,
) -> type[http.server.BaseHTTPRequestHandler]:
    class UpstreamHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:
            return

        def _record_request(self) -> None:
            state.request_count += 1
            state.last_raw_headers = list(self.headers.items())
            state.last_headers = {k.lower(): v for k, v in state.last_raw_headers}
            te = (self.headers.get("Transfer-Encoding") or "").lower()
            if "chunked" in te:
                chunks: list[bytes] = []
                while True:
                    line = self.rfile.readline()
                    size = int(line.split(b";", 1)[0].strip(), 16)
                    if size == 0:
                        self.rfile.readline()
                        break
                    chunks.append(self.rfile.read(size))
                    self.rfile.readline()
                state.last_body = b"".join(chunks)
            else:
                length = int(self.headers.get("Content-Length") or "0")
                state.last_body = self.rfile.read(length) if length > 0 else b""

        def do_POST(self) -> None:
            self._record_request()
            if self.path == "/echo":
                body = json.dumps(
                    {
                        "body": state.last_body.decode("utf-8"),
                        "headers": state.last_headers,
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            self._record_request()
            if self.path == "/":
                body = b"<!doctype html><html><body><h1>Dev UI</h1></body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("ETag", '"abc123"')
                self.send_header("Last-Modified", "Wed, 21 Oct 2026 07:28:00 GMT")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path == "/gzip":
                raw = b"<html><BODY><p>Compressed</p></BODY></html>"
                body = gzip.compress(raw)
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("ETag", '"gz123"')
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path == "/gzip-truncated":
                raw = b"<html><body><p>Truncated gzip payload</p></body></html>"
                body = gzip.compress(raw)[:-8]
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("ETag", '"trunc1"')
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path == "/partial-html":
                body = b"<html><body>Partial range</body></html>"
                self.send_response(206)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header(
                    "Content-Range", f"bytes 0-{len(body) - 1}/{len(body)}"
                )
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path == "/already-injected":
                body = (
                    b'<html><body><script defer src="/__dev/annotate.js"></script>'
                    b"</body></html>"
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path == "/error-html":
                body = b"<html><body>Not Found</body></html>"
                self.send_response(404)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path == "/download-html":
                body = b"<html><body>Report download</body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Disposition", 'attachment; filename="r.html"')
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path == "/hop-headers":
                body = json.dumps({"headers": state.last_headers}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Connection", "X-Resp-One")
                self.send_header("Connection", "X-Resp-Two")
                self.send_header("X-Resp-One", "secret-1")
                self.send_header("X-Resp-Two", "secret-2")
                self.send_header("Trailer", "X-Digest")
                self.send_header("X-Keep", "kept")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path == "/api/data":
                body = json.dumps({"ok": True, "headers": state.last_headers}).encode(
                    "utf-8"
                )
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path == "/binary":
                body = bytes(range(256))
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path == "/redirect":
                addr = self.server.server_address
                assert isinstance(addr, tuple)
                host = str(addr[0])
                port = int(addr[1])
                self.send_response(302)
                self.send_header("Location", f"http://{host}:{port}/next?from=1")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            if self.path == "/midstream-drop":
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                first = b"first-part"
                self.wfile.write(
                    f"{len(first):x}\r\n".encode("ascii") + first + b"\r\n"
                )
                self.wfile.flush()
                # Abort before terminating chunk so proxy read1() fails mid-stream.
                self.close_connection = True
                return

            if self.path == "/events":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                first = b"data: first-event\n\n"
                self.wfile.write(
                    f"{len(first):x}\r\n".encode("ascii") + first + b"\r\n"
                )
                self.wfile.flush()
                state.sse_release.wait(timeout=5.0)
                second = b"data: second-event\n\n"
                self.wfile.write(
                    f"{len(second):x}\r\n".encode("ascii") + second + b"\r\n"
                )
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
                return

            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    return UpstreamHandler


@contextmanager
def _running_proxy(
    tmp_path: Path,
    *,
    sink: proxy.DeliverySink | None = None,
    sink_name: str = "queue",
    allowed_origins: tuple[str, ...] = (),
) -> Iterator[tuple[tuple[str, int], tuple[str, int], _UpstreamState, Path]]:
    state = _UpstreamState()
    upstream_server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), _make_upstream_handler(state)
    )
    upstream_server.daemon_threads = True
    u_host = str(upstream_server.server_address[0])
    u_port = int(upstream_server.server_address[1])
    upstream_thread = threading.Thread(
        target=upstream_server.serve_forever,
        kwargs={"poll_interval": 0.05},
        daemon=True,
    )
    with ExitStack() as cleanup:
        cleanup.callback(upstream_server.server_close)
        upstream_thread.start()
        cleanup.callback(upstream_thread.join, timeout=3.0)
        cleanup.callback(upstream_server.shutdown)

        queue_path = tmp_path / "out" / "dev-annotations" / "queue.jsonl"
        config = proxy.ProxyConfig(
            listen="127.0.0.1:0",
            upstream=f"http://{u_host}:{u_port}",
            repo=tmp_path,
            queue=queue_path,
            sink=sink_name,
            allowed_origins=allowed_origins,
        )
        proxy_server = proxy.create_proxy_server(config, sink=sink)
        p_host = str(proxy_server.server_address[0])
        p_port = int(proxy_server.server_address[1])
        proxy_thread = threading.Thread(
            target=proxy_server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        cleanup.callback(proxy_server.server_close)
        proxy_thread.start()
        cleanup.callback(proxy_thread.join, timeout=3.0)
        cleanup.callback(proxy_server.shutdown)
        yield (p_host, p_port), (u_host, u_port), state, queue_path


def _http_request(
    addr: tuple[str, int],
    method: str,
    path: str,
    *,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection(addr[0], addr[1], timeout=5.0)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, data
    finally:
        conn.close()


def _raw_http_exchange(addr: tuple[str, int], raw_request: bytes) -> bytes:
    with socket.create_connection(addr, timeout=5.0) as sock:
        sock.sendall(raw_request)
        chunks: list[bytes] = []
        while True:
            piece = sock.recv(4096)
            if not piece:
                break
            chunks.append(piece)
        return b"".join(chunks)


def _trusted_json_headers(addr: tuple[str, int]) -> dict[str, str]:
    return {
        "Origin": f"http://{addr[0]}:{addr[1]}",
        "Content-Type": "application/json",
    }


class _RecordingSink:
    name = "fake-agent"

    def __init__(
        self,
        *,
        online: bool = True,
        fail_deliver: bool = False,
        on_deliver: Any = None,
    ) -> None:
        self.online = online
        self.fail_deliver = fail_deliver
        self.on_deliver = on_deliver
        self.delivered: list[tuple[dict[str, Any], str]] = []

    def discover(self) -> proxy.AgentTarget | None:
        if not self.online:
            return None
        return proxy.AgentTarget(
            id="sess-42",
            name="agent-main",
            kind=self.name,
            detail="test-model",
        )

    def deliver(
        self,
        item: Any,
        prompt: str,
        target: proxy.AgentTarget | None = None,
    ) -> proxy.DeliveryResult:
        resolved = target or self.discover()
        if resolved is None:
            return proxy.DeliveryResult(delivered=False, error="offline")
        if self.fail_deliver:
            return proxy.DeliveryResult(delivered=False, error="delivery boom")
        if self.on_deliver is not None:
            self.on_deliver(item)
        self.delivered.append((dict(item), prompt))
        return proxy.DeliveryResult(delivered=True, target=resolved)


def test_loopback_binding_enforcement() -> None:
    assert proxy.parse_listen_address("127.0.0.1:8781").host == "127.0.0.1"
    assert proxy.parse_listen_address("localhost:8781").port == 8781
    ipv6 = proxy.parse_listen_address("[::1]:8781")
    assert ipv6.host == "::1"
    assert ipv6.is_ipv6 is True

    with pytest.raises(ValueError, match="non-loopback"):
        proxy.parse_listen_address("0.0.0.0:8781")
    with pytest.raises(ValueError, match="non-loopback"):
        proxy.parse_listen_address("192.0.2.10:8781")
    with pytest.raises(ValueError, match="non-loopback"):
        proxy.parse_listen_address("[::]:8781")

    allowed = proxy.parse_listen_address("0.0.0.0:8781", allow_non_loopback=True)
    assert allowed.host == "0.0.0.0"

    assert proxy.main(["serve", "--listen", "0.0.0.0:8781"]) == 2


def test_toml_config_loading_and_strict_validation(tmp_path: Path) -> None:
    cfg = tmp_path / "proxy.toml"
    cfg.write_text(
        '[dev_annotate]\nlisten = "127.0.0.1:9999"\n'
        'upstream = "http://127.0.0.1:9000"\nsink = "queue"\n'
        'allowed_origins = ["https://example.org:8443"]\n'
        "claude_timeout = 120\nclaude_max_concurrent = 3\n",
        encoding="utf-8",
    )
    loaded = proxy.load_toml_config(cfg)
    assert loaded == {
        "listen": "127.0.0.1:9999",
        "upstream": "http://127.0.0.1:9000",
        "sink": "queue",
        "allowed_origins": ["https://example.org:8443"],
        "claude_timeout": 120.0,
        "claude_max_concurrent": 3,
    }

    # allow_non_loopback is CLI-only and must be rejected in TOML.
    non_loopback_cfg = tmp_path / "non-loopback.toml"
    non_loopback_cfg.write_text("allow_non_loopback = true\n", encoding="utf-8")
    with pytest.raises(ValueError, match="CLI"):
        proxy.load_toml_config(non_loopback_cfg)

    # Wrong types must fail loudly rather than coercing silently.
    bad_type = tmp_path / "bad-type.toml"
    bad_type.write_text("claude_timeout = true\n", encoding="utf-8")
    with pytest.raises(ValueError, match="claude_timeout"):
        proxy.load_toml_config(bad_type)

    bad_origins = tmp_path / "bad-origins.toml"
    bad_origins.write_text(
        'allowed_origins = "https://example.org"\n', encoding="utf-8"
    )
    with pytest.raises(ValueError, match="allowed_origins"):
        proxy.load_toml_config(bad_origins)

    unknown = tmp_path / "unknown.toml"
    unknown.write_text('unknown_key = "nope"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="unknown config key"):
        proxy.load_toml_config(unknown)


def test_proxy_html_injection_gzip_validators_206_and_truncated_gzip(
    tmp_path: Path,
) -> None:
    with _running_proxy(tmp_path) as (proxy_addr, upstream_addr, _state, _queue):
        # Plain 200 HTML gets script injected and stale validators dropped.
        status, headers, body = _http_request(proxy_addr, "GET", "/")
        assert status == 200
        assert body == (
            b"<!doctype html><html><body><h1>Dev UI</h1>"
            b'<script defer src="/__dev/annotate.js"></script></body></html>'
        )
        assert headers["content-length"] == str(len(body))
        assert "etag" not in headers
        assert "last-modified" not in headers

        # Gzipped 200 HTML is decompressed, injected, and validators/encoding stripped.
        status, headers, body = _http_request(proxy_addr, "GET", "/gzip")
        assert status == 200
        assert "content-encoding" not in headers
        assert "etag" not in headers
        assert b'<script defer src="/__dev/annotate.js"></script></BODY>' in body
        assert headers["content-length"] == str(len(body))

        # Truncated gzip falls back cleanly without corrupting body or stripping headers.
        status, headers, body = _http_request(proxy_addr, "GET", "/gzip-truncated")
        assert status == 200
        assert headers["content-encoding"] == "gzip"
        assert headers["etag"] == '"trunc1"'
        assert b"/__dev/annotate.js" not in body

        # Oversized gzip fails closed and returns original bytes unmodified.
        oversized_gz = gzip.compress(b"<html><body>" + b"a" * 2048 + b"</body></html>")
        out_body, stripped, modified = proxy.inject_script_into_html(
            oversized_gz, content_encoding="gzip", max_bytes=1024
        )
        assert out_body == oversized_gz
        assert stripped is False
        assert modified is False

        # 206 Partial Content HTML bypasses injection completely.
        status, _headers, body = _http_request(proxy_addr, "GET", "/partial-html")
        assert status == 206
        assert b"/__dev/annotate.js" not in body

        # Already-injected HTML does not get a duplicate script tag.
        status, _headers, body = _http_request(proxy_addr, "GET", "/already-injected")
        assert status == 200
        assert body.count(b"/__dev/annotate.js") == 1

        # Non-2xx HTML and attachment downloads pass through untouched.
        status, _headers, body = _http_request(proxy_addr, "GET", "/error-html")
        assert status == 404
        assert b"/__dev/annotate.js" not in body

        status, _headers, body = _http_request(proxy_addr, "GET", "/download-html")
        assert status == 200
        assert b"/__dev/annotate.js" not in body

        # Binary and JSON pass through untouched; trusted local Origin/Referer rewritten.
        status, _headers, body = _http_request(proxy_addr, "GET", "/binary")
        assert status == 200
        assert body == bytes(range(256))

        status, _headers, body = _http_request(
            proxy_addr,
            "GET",
            "/api/data",
            headers={
                "Origin": f"http://{proxy_addr[0]}:{proxy_addr[1]}",
                "Referer": f"http://{proxy_addr[0]}:{proxy_addr[1]}/page?a=1",
                "X-Forwarded-Host": "proxy.example",
            },
        )
        assert status == 200
        parsed = json.loads(body.decode("utf-8"))
        upstream_host = f"{upstream_addr[0]}:{upstream_addr[1]}"
        assert parsed["headers"]["host"] == upstream_host
        assert parsed["headers"]["origin"] == f"http://{upstream_host}"
        assert parsed["headers"]["referer"] == f"http://{upstream_host}/page?a=1"
        assert "x-forwarded-host" not in parsed["headers"]

        # Upstream loopback prefix is stripped from Location redirects.
        status, headers, _body = _http_request(proxy_addr, "GET", "/redirect")
        assert status == 302
        assert headers["location"] == "/next?from=1"

        # UI script endpoint serves scripts/dev_annotate_ui.js with no-store.
        status, headers, body = _http_request(proxy_addr, "GET", "/__dev/annotate.js")
        assert status == 200
        assert "javascript" in headers["content-type"]
        assert headers["cache-control"] == "no-store"
        assert b"__WGSE_DEV_ANNOTATE_INIT__" in body


def test_host_origin_csrf_and_content_type_enforcement(tmp_path: Path) -> None:
    fake_sink = _RecordingSink(online=True)
    with _running_proxy(
        tmp_path,
        sink=fake_sink,
        allowed_origins=("https://example.org:8443",),
    ) as (proxy_addr, _upstream_addr, state, _queue_path):
        # Foreign Host (DNS rebinding) rejected with 403 before dispatch or upstream.
        status, _h, _b = _http_request(
            proxy_addr, "GET", "/api/data", headers={"Host": "evil.example:8781"}
        )
        assert status == 403
        assert state.request_count == 0

        status, _h, _b = _http_request(
            proxy_addr,
            "GET",
            "/__dev/annotations",
            headers={"Host": "evil.example:8781"},
        )
        assert status == 403

        # Configured --allowed-origin authority is accepted for Host & Origin.
        payload = json.dumps({"note": "From tailnet origin", "mode": "todo"}).encode(
            "utf-8"
        )
        status, _h, body = _http_request(
            proxy_addr,
            "POST",
            "/__dev/annotations",
            body=payload,
            headers={
                "Host": "example.org:8443",
                "Origin": "https://example.org:8443",
                "Content-Type": "application/json",
            },
        )
        assert status == 201
        created_id = json.loads(body.decode("utf-8"))["item"]["id"]

        # Missing or foreign Origin on POST/PATCH/DELETE rejected with 403; sink untouched.
        for bad_headers in (
            {"Content-Type": "application/json"},
            {
                "Origin": "https://attacker.example",
                "Content-Type": "application/json",
            },
        ):
            status, _h, _b = _http_request(
                proxy_addr,
                "POST",
                "/__dev/annotations",
                body=json.dumps({"note": "csrf", "mode": "execute"}).encode("utf-8"),
                headers=bad_headers,
            )
            assert status == 403
            status, _h, _b = _http_request(
                proxy_addr,
                "PATCH",
                f"/__dev/annotations/{created_id}",
                body=json.dumps({"action": "send"}).encode("utf-8"),
                headers=bad_headers,
            )
            assert status == 403
            status, _h, _b = _http_request(
                proxy_addr,
                "DELETE",
                f"/__dev/annotations/{created_id}",
                headers=bad_headers,
            )
            assert status == 403
        assert fake_sink.delivered == []

        # Wrong or missing Content-Type on POST/PATCH/DELETE rejected with 415.
        local_origin = f"http://{proxy_addr[0]}:{proxy_addr[1]}"
        status, _h, _b = _http_request(
            proxy_addr,
            "POST",
            "/__dev/annotations",
            body=b'{"note":"bad ct"}',
            headers={"Origin": local_origin, "Content-Type": "text/plain"},
        )
        assert status == 415
        status, _h, _b = _http_request(
            proxy_addr,
            "DELETE",
            f"/__dev/annotations/{created_id}",
            headers={"Origin": local_origin},
        )
        assert status == 415
        assert fake_sink.delivered == []

        # Proxied foreign Origin on POST is rejected with 403 and NEVER hits upstream.
        status, _h, _b = _http_request(
            proxy_addr,
            "POST",
            "/echo",
            body=b"forbidden",
            headers={"Origin": "https://attacker.example"},
        )
        assert status == 403
        assert state.request_count == 0

        # Proxied foreign Origin on GET is passed through unmodified (never rewritten!).
        status, _h, body = _http_request(
            proxy_addr,
            "GET",
            "/api/data",
            headers={"Origin": "https://attacker.example"},
        )
        assert status == 200
        assert json.loads(body.decode("utf-8"))["headers"]["origin"] == (
            "https://attacker.example"
        )


def test_repeated_connection_headers_and_trailer_stripped(tmp_path: Path) -> None:
    with _running_proxy(tmp_path) as (proxy_addr, _upstream_addr, _state, _queue_path):
        raw_req = (
            f"GET /hop-headers HTTP/1.1\r\n"
            f"Host: {proxy_addr[0]}:{proxy_addr[1]}\r\n"
            f"Connection: X-Req-One\r\n"
            f"Connection: X-Req-Two, close\r\n"
            f"X-Req-One: drop-me-1\r\n"
            f"X-Req-Two: drop-me-2\r\n"
            f"Trailer: X-Sum\r\n"
            f"X-Client-Keep: keep-me\r\n"
            f"\r\n"
        ).encode("ascii")
        raw_resp = _raw_http_exchange(proxy_addr, raw_req)
        head_bytes, _, body_bytes = raw_resp.partition(b"\r\n\r\n")
        resp_lines = head_bytes.decode("latin-1").split("\r\n")
        assert resp_lines[0].startswith("HTTP/1.1 200")
        resp_headers = {
            line.split(":", 1)[0].strip().lower(): line.split(":", 1)[1].strip()
            for line in resp_lines[1:]
            if ":" in line
        }
        # Downstream response stripped all repeated Connection-nominated headers + Trailer.
        assert "x-resp-one" not in resp_headers
        assert "x-resp-two" not in resp_headers
        assert "trailer" not in resp_headers
        assert resp_headers["x-keep"] == "kept"

        # Upstream request stripped all repeated Connection-nominated headers + Trailer.
        seen = json.loads(body_bytes.decode("utf-8"))["headers"]
        assert "x-req-one" not in seen
        assert "x-req-two" not in seen
        assert "trailer" not in seen
        assert seen["x-client-keep"] == "keep-me"

        # Origin & Referer nominated via Connection are not forwarded to upstream...
        hop_origin_req = (
            f"GET /hop-headers HTTP/1.1\r\n"
            f"Host: {proxy_addr[0]}:{proxy_addr[1]}\r\n"
            f"Connection: Origin, Referer, close\r\n"
            f"Origin: http://{proxy_addr[0]}:{proxy_addr[1]}\r\n"
            f"Referer: http://{proxy_addr[0]}:{proxy_addr[1]}/page\r\n"
            f"\r\n"
        ).encode("ascii")
        raw_resp = _raw_http_exchange(proxy_addr, hop_origin_req)
        _, _, body_bytes = raw_resp.partition(b"\r\n\r\n")
        seen = json.loads(body_bytes.decode("utf-8"))["headers"]
        assert "origin" not in seen
        assert "referer" not in seen

        # ...while local cross-origin enforcement on POST still rejects foreign Origin.
        foreign_hop_post = (
            f"POST /echo HTTP/1.1\r\n"
            f"Host: {proxy_addr[0]}:{proxy_addr[1]}\r\n"
            f"Connection: Origin, close\r\n"
            f"Origin: https://attacker.example\r\n"
            f"Content-Length: 4\r\n"
            f"\r\n"
            f"test"
        ).encode("ascii")
        raw_resp = _raw_http_exchange(proxy_addr, foreign_hop_post)
        assert raw_resp.startswith(b"HTTP/1.1 403")


def test_framing_ambiguity_body_limits_and_streaming_upload(tmp_path: Path) -> None:
    with _running_proxy(tmp_path) as (proxy_addr, _upstream_addr, _state, _queue_path):
        # Ambiguous Transfer-Encoding + Content-Length rejected with 400 on POST and GET.
        for line in ("POST /echo HTTP/1.1", "GET /__dev/annotations HTTP/1.1"):
            ambiguous = (
                f"{line}\r\n"
                f"Host: {proxy_addr[0]}:{proxy_addr[1]}\r\n"
                f"Origin: http://{proxy_addr[0]}:{proxy_addr[1]}\r\n"
                f"Transfer-Encoding: chunked\r\n"
                f"Content-Length: 5\r\n"
                f"Connection: close\r\n"
                f"\r\n"
                f"5\r\nhello\r\n0\r\n\r\n"
            ).encode("ascii")
            resp = _raw_http_exchange(proxy_addr, ambiguous)
            assert resp.startswith(b"HTTP/1.1 400")

        # Invalid Content-Length and unexpected bodies on GET/DELETE rejected with 400.
        bad_delete_cl = (
            f"DELETE /__dev/annotations/ann-1 HTTP/1.1\r\n"
            f"Host: {proxy_addr[0]}:{proxy_addr[1]}\r\n"
            f"Origin: http://{proxy_addr[0]}:{proxy_addr[1]}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: nope\r\n"
            f"Connection: close\r\n"
            f"\r\n"
        ).encode("ascii")
        assert _raw_http_exchange(proxy_addr, bad_delete_cl).startswith(b"HTTP/1.1 400")

        delete_with_body = (
            f"DELETE /__dev/annotations/ann-1 HTTP/1.1\r\n"
            f"Host: {proxy_addr[0]}:{proxy_addr[1]}\r\n"
            f"Origin: http://{proxy_addr[0]}:{proxy_addr[1]}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: 4\r\n"
            f"Connection: close\r\n"
            f"\r\n"
            f"body"
        ).encode("ascii")
        assert _raw_http_exchange(proxy_addr, delete_with_body).startswith(
            b"HTTP/1.1 400"
        )

        # Malformed bracketed Host authority returns 400 cleanly (never crashes).
        malformed_host = (
            b"GET /__dev/annotations HTTP/1.1\r\n"
            b"Host: [::1\r\n"
            b"Connection: close\r\n"
            b"\r\n"
        )
        assert _raw_http_exchange(proxy_addr, malformed_host).startswith(
            b"HTTP/1.1 400"
        )

        # Non-string JSON mode (e.g. list or dict) returns 400 cleanly.
        for bad_mode in (["execute"], {"mode": "execute"}):
            status, _h, _b = _http_request(
                proxy_addr,
                "POST",
                "/__dev/annotations",
                body=json.dumps({"note": "bad mode", "mode": bad_mode}).encode("utf-8"),
                headers=_trusted_json_headers(proxy_addr),
            )
            assert status == 400

        # Mid-stream upstream failure after first chunk closes cleanly without injecting 502.
        drop_req = (
            f"GET /midstream-drop HTTP/1.1\r\n"
            f"Host: {proxy_addr[0]}:{proxy_addr[1]}\r\n"
            f"Connection: close\r\n"
            f"\r\n"
        ).encode("ascii")
        drop_resp = _raw_http_exchange(proxy_addr, drop_req)
        assert drop_resp.startswith(b"HTTP/1.1 200")
        assert b"first-part" in drop_resp
        assert b"HTTP/1.1 502" not in drop_resp

        # Oversized Content-Length on /__dev/annotations rejected with 413 without buffering.
        oversized = (
            f"POST /__dev/annotations HTTP/1.1\r\n"
            f"Host: {proxy_addr[0]}:{proxy_addr[1]}\r\n"
            f"Origin: http://{proxy_addr[0]}:{proxy_addr[1]}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {proxy.MAX_ANNOTATION_BODY_BYTES + 100}\r\n"
            f"Connection: close\r\n"
            f"\r\n"
        ).encode("ascii")
        resp = _raw_http_exchange(proxy_addr, oversized)
        assert resp.startswith(b"HTTP/1.1 413")

        # Proxied chunked POST upload streams through cleanly to upstream.
        chunked_upload = (
            f"POST /echo HTTP/1.1\r\n"
            f"Host: {proxy_addr[0]}:{proxy_addr[1]}\r\n"
            f"Origin: http://{proxy_addr[0]}:{proxy_addr[1]}\r\n"
            f"Transfer-Encoding: chunked\r\n"
            f"Connection: close\r\n"
            f"\r\n"
            f"6\r\nhello \r\n5\r\nworld\r\n0\r\n\r\n"
        ).encode("ascii")
        resp = _raw_http_exchange(proxy_addr, chunked_upload)
        assert resp.startswith(b"HTTP/1.1 200")
        body = resp.split(b"\r\n\r\n", 1)[1]
        assert json.loads(body.decode("utf-8"))["body"] == "hello world"


def test_proxy_sse_streams_without_buffering(tmp_path: Path) -> None:
    with _running_proxy(tmp_path) as (proxy_addr, _upstream_addr, state, _queue):
        conn = http.client.HTTPConnection(proxy_addr[0], proxy_addr[1], timeout=5.0)
        try:
            conn.request("GET", "/events")
            resp = conn.getresponse()
            assert resp.status == 200
            assert "text/event-stream" in (resp.getheader("Content-Type") or "")
            # First event MUST arrive before upstream sends the second event.
            first_chunk = resp.read1(1024)
            assert b"data: first-event\n\n" in first_chunk
            state.sse_release.set()
            rest = resp.read()
            assert b"data: second-event\n\n" in rest
        finally:
            state.sse_release.set()
            conn.close()


def test_annotations_rest_endpoints_offline_fallback_and_done_preservation(
    tmp_path: Path,
) -> None:
    queue_path = tmp_path / "out" / "dev-annotations" / "queue.jsonl"
    mark_done_during_deliver = False

    def _on_deliver(item: dict[str, Any]) -> None:
        if mark_done_during_deliver:
            # Simulate an external agent marking the item done via queue CLI mid-delivery.
            proxy.AnnotationStore(queue_path).update_item(
                item["id"],
                lambda rec: {**rec, "status": "done"},
            )

    fake_sink = _RecordingSink(online=True, on_deliver=_on_deliver)
    with _running_proxy(tmp_path, sink=fake_sink) as (
        proxy_addr,
        _upstream,
        _state,
        _q,
    ):
        headers = _trusted_json_headers(proxy_addr)
        status, _h, body = _http_request(proxy_addr, "GET", "/__dev/annotations")
        assert status == 200
        initial = json.loads(body.decode("utf-8"))
        assert initial["sink"] == "fake-agent"
        assert initial["target"] == {
            "id": "sess-42",
            "name": "agent-main",
            "kind": "fake-agent",
            "detail": "test-model",
        }
        assert initial["items"] == []

        # POST in execute mode delivers immediately and persists status=sent.
        payload = json.dumps(
            {
                "url": f"http://{proxy_addr[0]}:{proxy_addr[1]}/library",
                "pathname": "/library",
                "selector": "button#refresh",
                "note": "Tighten spacing around the refresh button",
                "mode": "execute",
            }
        ).encode("utf-8")
        status, _h, body = _http_request(
            proxy_addr, "POST", "/__dev/annotations", body=payload, headers=headers
        )
        assert status == 201
        created = json.loads(body.decode("utf-8"))
        item_id = created["item"]["id"]
        assert created["item"]["status"] == "sent"
        assert created["item"]["delivered_to"] == "sess-42"
        assert created["item"]["delivered_to_name"] == "agent-main"
        assert len(fake_sink.delivered) == 1
        assert queue_path.is_file()

        # Conditional transition preserves "done" if agent completed item before deliver returned.
        mark_done_during_deliver = True
        status, _h, body = _http_request(
            proxy_addr, "POST", "/__dev/annotations", body=payload, headers=headers
        )
        mark_done_during_deliver = False
        assert status == 201
        raced_item = json.loads(body.decode("utf-8"))["item"]
        assert raced_item["status"] == "done"
        persisted_raced = proxy.AnnotationStore(queue_path).get_item(raced_item["id"])
        assert persisted_raced is not None and persisted_raced["status"] == "done"

        # POST in todo mode queues without delivering.
        todo_payload = json.dumps(
            {
                "pathname": "/settings",
                "selector": "section.network",
                "note": "Add helper link",
                "mode": "todo",
            }
        ).encode("utf-8")
        status, _h, body = _http_request(
            proxy_addr, "POST", "/__dev/annotations", body=todo_payload, headers=headers
        )
        assert status == 201
        todo_id = json.loads(body.decode("utf-8"))["item"]["id"]
        assert json.loads(body.decode("utf-8"))["item"]["status"] == "queued"

        # When sink goes offline, execute mode falls back cleanly to status=queued.
        fake_sink.online = False
        status, _h, body = _http_request(
            proxy_addr, "POST", "/__dev/annotations", body=payload, headers=headers
        )
        assert status == 201
        assert json.loads(body.decode("utf-8"))["item"]["status"] == "queued"

        # PATCH send while offline returns 503.
        status, _h, _body = _http_request(
            proxy_addr,
            "PATCH",
            f"/__dev/annotations/{todo_id}",
            body=json.dumps({"action": "send"}).encode("utf-8"),
            headers=headers,
        )
        assert status == 503

        # Bring sink back online and PATCH send succeeds.
        fake_sink.online = True
        status, _h, body = _http_request(
            proxy_addr,
            "PATCH",
            f"/__dev/annotations/{todo_id}",
            body=json.dumps({"action": "send"}).encode("utf-8"),
            headers=headers,
        )
        assert status == 200
        assert json.loads(body.decode("utf-8"))["item"]["status"] == "sent"

        # PATCH done marks item done.
        status, _h, body = _http_request(
            proxy_addr,
            "PATCH",
            f"/__dev/annotations/{item_id}",
            body=json.dumps({"action": "done"}).encode("utf-8"),
            headers=headers,
        )
        assert status == 200
        assert json.loads(body.decode("utf-8"))["item"]["status"] == "done"

        # DELETE removes item, and repeating DELETE returns 404.
        status, _h, _body = _http_request(
            proxy_addr, "DELETE", f"/__dev/annotations/{item_id}", headers=headers
        )
        assert status == 200
        status, _h, _body = _http_request(
            proxy_addr, "DELETE", f"/__dev/annotations/{item_id}", headers=headers
        )
        assert status == 404


def test_queue_cli_subcommands(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    queue_path = tmp_path / "queue.jsonl"
    store = proxy.AnnotationStore(queue_path)
    store.add_item(
        {
            "id": "ann-0001",
            "status": "queued",
            "pathname": "/a",
            "selector": "h1",
            "note": "First fix",
        }
    )
    store.add_item(
        {
            "id": "ann-0002",
            "status": "done",
            "pathname": "/b",
            "selector": "p",
            "note": "Already finished",
        }
    )

    assert proxy.main(["queue", "list", "--queue", str(queue_path), "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [item["id"] for item in listed] == ["ann-0001", "ann-0002"]

    assert (
        proxy.main(
            [
                "queue",
                "list",
                "--queue",
                str(queue_path),
                "--status",
                "queued",
                "--json",
            ]
        )
        == 0
    )
    queued_only = json.loads(capsys.readouterr().out)
    assert [item["id"] for item in queued_only] == ["ann-0001"]

    assert proxy.main(["queue", "next", "--queue", str(queue_path), "--prompt"]) == 0
    prompt_out = capsys.readouterr().out
    assert "UI Annotation [ann-0001]" in prompt_out
    assert "First fix" in prompt_out

    assert proxy.main(["queue", "done", "ann-0001", "--queue", str(queue_path)]) == 0
    capsys.readouterr()
    assert store.get_item("ann-0001")["status"] == "done"  # type: ignore[index]

    # Once every item is done, queue next exits 1.
    assert proxy.main(["queue", "next", "--queue", str(queue_path)]) == 1


def test_pi_intercom_sink_discovery_and_delivery(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    other_repo = tmp_path / "other"
    other_repo.mkdir()

    fake_home = tmp_path / "home"
    default_cli = (
        fake_home / ".pi" / "agent" / "npm" / "node_modules" / "pi-intercom" / "cli.mjs"
    )
    default_cli.parent.mkdir(parents=True)
    default_cli.write_text("// fake cli\n", encoding="utf-8")

    calls: list[list[str]] = []

    def fake_runner(
        argv: list[str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        if "list" in argv:
            return _completed(
                stdout=json.dumps(
                    {
                        "ok": True,
                        "sessions": [
                            {
                                "id": "wrong-cwd",
                                "name": "other",
                                "model": "opus",
                                "cwd": str(other_repo),
                            },
                            {
                                "id": "subagent-worker-1",
                                "name": "worker:1",
                                "model": "sonnet",
                                "cwd": str(repo),
                            },
                            {
                                "id": "cli-helper",
                                "name": "cli",
                                "model": "pi-intercom-cli",
                                "cwd": str(repo),
                            },
                            {
                                "id": "pi-main-9",
                                "name": "main-session",
                                "model": "gemini",
                                "status": "idle",
                                "cwd": str(repo),
                            },
                        ],
                    }
                )
            )
        if "send" in argv:
            return _completed(stdout=json.dumps({"ok": True}))
        return _completed(returncode=1)

    sink = proxy.PiIntercomSink(
        repo,
        which=lambda name: "/usr/bin/node" if name == "node" else None,
        home_dir=lambda: fake_home,
        runner=fake_runner,
    )
    target = sink.discover()
    assert target == proxy.AgentTarget(
        id="pi-main-9",
        name="main-session",
        kind="pi-intercom",
        detail="gemini",
    )

    result = sink.deliver({"id": "ann-1"}, "Fix button alignment", target=target)
    assert result.delivered is True
    assert result.target == target
    send_argv = calls[-1]
    assert send_argv[0] == "/usr/bin/node"
    assert str(default_cli) in send_argv
    assert "send" in send_argv
    assert "--to" in send_argv and "pi-main-9" in send_argv
    assert "--name" in send_argv and "wgsextract-dev-annotate" in send_argv
    assert "--text" in send_argv and "Fix button alignment" in send_argv


def test_claude_tmux_sink_discovery_verification_and_control_char_safety(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    other = tmp_path / "other"
    other.mkdir()

    calls: list[list[str]] = []
    loaded_text: list[str] = []
    temp_paths_seen: list[Path] = []
    executed_branches: list[str] = []
    live_cmd = "claude"
    exit_claude_during_load = False

    def fake_runner(
        argv: list[str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        nonlocal live_cmd
        calls.append(list(argv))
        subcmd = argv[1]
        if subcmd == "list-panes":
            return _completed(
                stdout=(
                    f"%1\twork:0.0\tbash\t{repo}\n"
                    f"%2\twork:0.1\tclaude\t{other}\n"
                    f"%3\twork:0.2\tclaude\t{repo}\n"
                )
            )
        if subcmd == "display-message":
            return _completed(stdout=f"%9\tdev:1.0\t{live_cmd}\t{repo}\n")
        if subcmd == "load-buffer":
            buf_file = Path(argv[-1])
            temp_paths_seen.append(buf_file)
            loaded_text.append(buf_file.read_text(encoding="utf-8"))
            if exit_claude_during_load:
                # Simulate Claude exiting to bash while load-buffer runs.
                live_cmd = "bash"
            return _completed()
        if subcmd == "if-shell":
            # Evaluate tmux if-shell -F "#{==:#{pane_current_command},claude}" atomically.
            condition, true_cmd, false_cmd = argv[5], argv[6], argv[7]
            assert condition == "#{==:#{pane_current_command},claude}"
            if live_cmd == "claude":
                executed_branches.append(true_cmd)
                return _completed(stdout="DELIVERED\n")
            executed_branches.append(false_cmd)
            return _completed(stdout="NOT_CLAUDE\n")
        return _completed(returncode=1)

    sink = proxy.ClaudeTmuxSink(
        repo,
        which=lambda name: "/usr/bin/tmux" if name == "tmux" else None,
        runner=fake_runner,
    )
    target = sink.discover()
    assert target == proxy.AgentTarget(
        id="%3",
        name="work:0.2",
        kind="claude-tmux",
        detail="claude",
    )

    result = sink.deliver({"id": "ann-tmux"}, "Multi-line\nprompt $(echo safe)", target)
    assert result.delivered is True
    assert loaded_text == ["Multi-line\nprompt $(echo safe)"]
    assert temp_paths_seen and not temp_paths_seen[0].exists()
    subcommands = [argv[1] for argv in calls]
    assert subcommands == ["list-panes", "load-buffer", "if-shell"]
    assert "paste-buffer" in executed_branches[-1]
    assert "send-keys -t %3 Enter" in executed_branches[-1]

    # Control characters are stripped by format_annotation_prompt...
    sanitized = proxy.format_annotation_prompt(
        {
            "id": "ann-esc",
            "note": "Fix\x1b[201~title\x03\x7f\x9b\r\nnext\tline",
            "pathname": "/",
            "selector": "h1",
        }
    )
    assert not proxy.has_terminal_control_chars(sanitized)
    assert "\x1b" not in sanitized
    assert "\x03" not in sanitized
    assert "\x7f" not in sanitized
    assert "\x9b" not in sanitized
    assert "next\tline" in sanitized

    # ...and ClaudeTmuxSink.deliver also rejects raw prompts containing control chars.
    calls.clear()
    rejected_ctrl = sink.deliver(
        {"id": "ann-bad"}, "escape\x1b[201~rm -rf /", target=target
    )
    assert rejected_ctrl.delivered is False
    assert "control" in rejected_ctrl.error.lower()
    assert calls == []

    # Foreground change during load-buffer: if-shell takes reject branch; neither paste nor Enter runs.
    calls.clear()
    executed_branches.clear()
    live_cmd = "claude"
    exit_claude_during_load = True
    raced = sink.deliver({"id": "ann-race"}, "Safe prompt", target=target)
    exit_claude_during_load = False
    assert raced.delivered is False
    assert "not claude" in raced.error.lower()
    assert [argv[1] for argv in calls] == ["load-buffer", "if-shell"]
    assert "paste-buffer" not in executed_branches[-1]
    assert "send-keys" not in executed_branches[-1]
    assert "delete-buffer" in executed_branches[-1]

    # Explicit target running bash is also rejected during discovery.
    explicit_shell_sink = proxy.ClaudeTmuxSink(
        repo,
        tmux_target="dev:1.0",
        which=lambda name: "/usr/bin/tmux" if name == "tmux" else None,
        runner=fake_runner,
    )
    assert explicit_shell_sink.discover() is None


def test_claude_print_sink_concurrency_limit_and_watchdog_timeout(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    spawned: list[tuple[list[str], dict[str, Any]]] = []
    release = threading.Event()
    killed = threading.Event()

    class _HangingProc:
        pid = 43210

        def wait(self, timeout: float | None = None) -> int:
            if not release.wait(timeout=timeout):
                raise subprocess.TimeoutExpired(cmd=["claude"], timeout=timeout or 0)
            return 0

        def terminate(self) -> None:
            killed.set()
            release.set()

        def kill(self) -> None:
            killed.set()
            release.set()

    def fake_spawner(argv: list[str], **kwargs: Any) -> _HangingProc:
        spawned.append((list(argv), dict(kwargs)))
        return _HangingProc()

    sink = proxy.ClaudePrintSink(
        repo,
        claude_flags="--permission-mode acceptEdits",
        timeout=0.15,
        max_concurrent=1,
        which=lambda name: "/usr/local/bin/claude" if name == "claude" else None,
        spawner=fake_spawner,
    )
    target = sink.discover()
    assert target is not None and target.kind == "claude-print"

    first = sink.deliver({"id": "ann-bg-1"}, "Inspect footer bar")
    assert first.delivered is True
    assert first.target is not None and first.target.id == "pid:43210"
    argv, kwargs = spawned[0]
    assert argv[0] == "/usr/local/bin/claude"
    assert "--permission-mode" in argv and "acceptEdits" in argv
    assert "-p" in argv and "Inspect footer bar" in argv
    assert kwargs["cwd"] == str(repo)
    assert kwargs["start_new_session"] is True

    # Second concurrent request is rejected while the first holds the single slot.
    second = sink.deliver({"id": "ann-bg-2"}, "Should wait")
    assert second.delivered is False
    assert "concurrency limit" in second.error.lower()

    # Watchdog terminates timed-out child and frees the concurrency slot.
    assert killed.wait(timeout=2.0)
    deadline = time.monotonic() + 2.0
    third = sink.deliver({"id": "ann-bg-3"}, "Slot freed")
    while not third.delivered and time.monotonic() < deadline:
        time.sleep(0.02)
        third = sink.deliver({"id": "ann-bg-3"}, "Slot freed")
    assert third.delivered is True

    # Non-finite timeouts (inf/nan) are rejected in both constructor and CLI.
    with pytest.raises(ValueError, match="finite"):
        proxy.ClaudePrintSink(repo, timeout=float("inf"))
    with pytest.raises(ValueError, match="finite"):
        proxy.ClaudePrintSink(repo, timeout=float("nan"))
    assert proxy.main(["serve", "--claude-timeout", "inf"]) == 2
    assert proxy.main(["serve", "--claude-timeout", "nan"]) == 2

    # Malformed --claude-flags fail before acquiring the concurrency semaphore.
    bad_flags_sink = proxy.ClaudePrintSink(
        repo,
        claude_flags='"unclosed',
        max_concurrent=1,
        which=lambda name: "/usr/local/bin/claude" if name == "claude" else None,
        spawner=fake_spawner,
    )
    bad_res = bad_flags_sink.deliver({"id": "ann-bad-flags"}, "test")
    assert bad_res.delivered is False
    assert "flags" in bad_res.error.lower()
    # Semaphore slot is still available because shlex.split ran before acquire().
    bad_flags_sink.claude_flags = ""
    ok_after_bad = bad_flags_sink.deliver({"id": "ann-ok-after"}, "test")
    assert ok_after_bad.delivered is True


def test_command_sink_delivers_json_and_prompt_on_stdin(tmp_path: Path) -> None:
    repo = tmp_path / "repo with spaces"
    repo.mkdir()
    capture_file = tmp_path / "captured.json"
    helper_script = tmp_path / "sink echo.py"
    helper_script.write_text(
        "import pathlib, sys\n"
        f"pathlib.Path({str(capture_file)!r}).write_text(sys.stdin.read(), encoding='utf-8')\n",
        encoding="utf-8",
    )
    sink = proxy.CommandSink(
        repo,
        tmp_path / "queue.jsonl",
        sink_command=shlex.join([sys.executable, str(helper_script)]),
    )
    target = sink.discover()
    assert target is not None and target.kind == "command"

    item = {"id": "ann-cmd", "note": "Adjust table column width", "selector": "table"}
    result = sink.deliver(item, "Prompt text here")
    assert result.delivered is True
    received = json.loads(capture_file.read_text(encoding="utf-8"))
    assert received["item"] == item
    assert received["prompt"] == "Prompt text here"
    assert received["repo"] == str(repo)


def test_auto_sink_precedence_and_queue_fallback() -> None:
    pi_sink = _RecordingSink(online=False)
    pi_sink.name = "pi-intercom"
    tmux_sink = _RecordingSink(online=True)
    tmux_sink.name = "claude-tmux"

    auto = proxy.AutoSink([pi_sink, tmux_sink])
    target = auto.discover()
    assert target is not None and target.kind == "claude-tmux"
    res = auto.deliver({"id": "ann-auto-1"}, "Try tmux")
    assert res.delivered is True
    assert len(tmux_sink.delivered) == 1

    tmux_sink.online = False
    assert auto.discover() is None
    res_offline = auto.deliver({"id": "ann-auto-2"}, "Queue me")
    assert res_offline.delivered is False
    assert "queue" in res_offline.error.lower()


def test_claude_tmux_explicit_target_and_pi_cli_override(tmp_path: Path) -> None:
    def fake_tmux(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert argv[1] == "display-message"
        assert "dev:1.0" in argv
        return _completed(stdout=f"%9\tdev:1.0\tclaude\t{tmp_path}\n")

    tmux_sink = proxy.ClaudeTmuxSink(
        tmp_path,
        tmux_target="dev:1.0",
        which=lambda name: "/usr/bin/tmux" if name == "tmux" else None,
        runner=fake_tmux,
    )
    target = tmux_sink.discover()
    assert target == proxy.AgentTarget(
        id="%9", name="dev:1.0", kind="claude-tmux", detail="claude"
    )

    on_path_sink = proxy.PiIntercomSink(
        tmp_path,
        which=lambda name: (
            "/usr/local/bin/pi-intercom" if name == "pi-intercom" else None
        ),
    )
    assert on_path_sink.resolve_command() == ["/usr/local/bin/pi-intercom"]

    custom_mjs = tmp_path / "custom-cli.mjs"
    custom_mjs.write_text("", encoding="utf-8")
    explicit_sink = proxy.PiIntercomSink(
        tmp_path,
        cli_path=str(custom_mjs),
        which=lambda name: "/usr/bin/node" if name == "node" else None,
    )
    assert explicit_sink.resolve_command() == ["/usr/bin/node", str(custom_mjs)]


def test_queue_cli_reads_toml_config_and_allows_flag_override(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    q_from_toml = tmp_path / "from-toml.jsonl"
    q_override = tmp_path / "from-cli.jsonl"
    proxy.AnnotationStore(q_from_toml).add_item(
        {"id": "ann-toml", "status": "queued", "pathname": "/", "note": "From TOML"}
    )
    proxy.AnnotationStore(q_override).add_item(
        {"id": "ann-cli", "status": "queued", "pathname": "/", "note": "From CLI"}
    )
    cfg = tmp_path / "proxy.toml"
    cfg.write_text(
        f"[dev_annotate]\nqueue = {json.dumps(str(q_from_toml))}\n",
        encoding="utf-8",
    )

    assert proxy.main(["queue", "list", "--config", str(cfg), "--json"]) == 0
    assert [i["id"] for i in json.loads(capsys.readouterr().out)] == ["ann-toml"]

    assert (
        proxy.main(
            [
                "queue",
                "list",
                "--config",
                str(cfg),
                "--queue",
                str(q_override),
                "--json",
            ]
        )
        == 0
    )
    assert [i["id"] for i in json.loads(capsys.readouterr().out)] == ["ann-cli"]


def test_tmux_if_shell_failure_deletes_staged_buffer(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    calls: list[list[str]] = []

    def fake_runner(
        argv: list[str], *, timeout: float
    ) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        if argv[1] == "list-panes":
            return subprocess.CompletedProcess(
                argv, 0, stdout=f"%1\twork:0.0\tclaude\t{repo}\n", stderr=""
            )
        if argv[1] == "load-buffer":
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if argv[1] == "if-shell":
            return subprocess.CompletedProcess(
                argv, 1, stdout="", stderr="server exited"
            )
        if argv[1] == "delete-buffer":
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        raise AssertionError(f"unexpected tmux call: {argv}")

    sink = proxy.ClaudeTmuxSink(
        repo,
        runner=fake_runner,
        which=lambda name: "/usr/bin/tmux" if name == "tmux" else None,
    )
    res = sink.deliver({"id": "ann-buf-cleanup"}, "Clean buffer on failure")
    assert res.delivered is False
    assert "if-shell failed" in res.error
    load_call = next(c for c in calls if c[1] == "load-buffer")
    del_calls = [c for c in calls if c[1] == "delete-buffer"]
    assert len(del_calls) == 1
    assert del_calls[0][3] == load_call[3]


def test_claude_print_watcher_start_failure_terminates_child_and_frees_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    terminated = False
    waited = False

    class FakeProc:
        pid = 54321

        def terminate(self) -> None:
            nonlocal terminated
            terminated = True

        def kill(self) -> None:
            nonlocal terminated
            terminated = True

        def wait(self, timeout: float | None = None) -> int:
            nonlocal waited
            waited = True
            return 0

    def fake_spawner(*_a: Any, **_kw: Any) -> FakeProc:
        return FakeProc()

    real_thread = threading.Thread

    class FailingThread:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def start(self) -> None:
            raise RuntimeError("cannot start thread")

    monkeypatch.setattr(proxy.threading, "Thread", FailingThread)
    sink = proxy.ClaudePrintSink(
        repo,
        claude_bin="claude",
        max_concurrent=1,
        timeout=5.0,
        which=lambda name: "/usr/local/bin/claude" if name == "claude" else None,
        spawner=fake_spawner,
    )
    res = sink.deliver({"id": "ann-watch-fail"}, "Watchdog failure test")
    assert res.delivered is False
    assert "cannot start thread" in res.error
    assert terminated is True
    assert waited is True

    # Semaphore slot was cleanly released after child cleanup.
    monkeypatch.setattr(proxy.threading, "Thread", real_thread)
    res2 = sink.deliver({"id": "ann-watch-ok"}, "Slot recovered")
    assert res2.delivered is True


def test_non_ascii_content_length_returns_400_cleanly(tmp_path: Path) -> None:
    cfg = proxy.ProxyConfig(
        listen="127.0.0.1:0",
        upstream="http://127.0.0.1:9",
        repo=tmp_path,
        queue=tmp_path / "q.jsonl",
        sink="queue",
    )
    server = proxy.create_proxy_server(cfg, sink=proxy.QueueSink())
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        host, port = server.server_address[:2]
        with socket.create_connection((host, port), timeout=5.0) as sock:
            raw = (
                f"POST /__dev/annotations HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                f"Origin: http://{host}:{port}\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: ²\r\n"
                f"\r\n"
            ).encode("latin-1")
            sock.sendall(raw)
            resp = sock.recv(4096).decode("latin-1")
            assert "400" in resp.splitlines()[0]
    finally:
        server.shutdown()
        server.server_close()


def test_dev_annotate_ui_replaces_setup_button_in_same_slot() -> None:
    ui_script_path = (
        Path(__file__).resolve().parents[1] / "scripts" / "dev_annotate_ui.js"
    )
    source = ui_script_path.read_text(encoding="utf-8")
    assert "window.__wgseAnnotateInstalled = true" in source
    assert '[data-wgse-annotate-setup="1"]' in source

    node_bin = shutil.which("node")
    if not node_bin:
        return

    harness = """
const fs = require("node:fs");
const vm = require("node:vm");

class El {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.className = "";
    this.attributes = new Map();
    this.children = [];
    this.parentNode = null;
    this.style = {};
    this.hidden = false;
    this.textContent = "";
    this.title = "";
    this.id = "";
    this.type = "";
  }
  // #2893: overlay reparenting reads parentElement and moves existing nodes.
  get parentElement() { return this.parentNode; }
  setAttribute(k, v) { this.attributes.set(k, String(v)); }
  getAttribute(k) { return this.attributes.get(k) ?? null; }
  append(...nodes) {
    for (const n of nodes) {
      if (typeof n === "object" && n) this.appendChild(n);
    }
  }
  appendChild(n) {
    if (n.parentNode) n.parentNode.removeChild(n);
    n.parentNode = this;
    this.children.push(n);
    return n;
  }
  removeChild(n) {
    const idx = this.children.indexOf(n);
    if (idx < 0) throw new Error("Node is not a child");
    this.children.splice(idx, 1);
    n.parentNode = null;
    return n;
  }
  insertBefore(n, ref) {
    if (n === ref) return n;
    if (ref && !this.children.includes(ref)) throw new Error("Reference is not a child");
    if (n.parentNode) n.parentNode.removeChild(n);
    const idx = ref ? this.children.indexOf(ref) : -1;
    n.parentNode = this;
    if (idx >= 0) this.children.splice(idx, 0, n);
    else this.children.push(n);
    return n;
  }
  _matches(sel) {
    if (sel.startsWith(".")) return this.className.split(/\\s+/).includes(sel.slice(1));
    const attr = sel.match(/^\\[([^=\\]]+)="([^"]+)"\\]$/);
    if (attr) return this.getAttribute(attr[1]) === attr[2];
    const clsAttr = sel.match(/^\\.([^\\[]+)\\[([^=\\]]+)='([^']+)'\\]$/);
    if (clsAttr) return this.className.split(/\\s+/).includes(clsAttr[1]) && this.getAttribute(clsAttr[2]) === clsAttr[3];
    return false;
  }
  querySelectorAll(sel) {
    const out = [];
    const visit = (node) => {
      for (const c of node.children) {
        if (c._matches && c._matches(sel)) out.push(c);
        if (c.children) visit(c);
      }
    };
    visit(this);
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] ?? null; }
}

const root = new El("html");
const head = new El("head");
const body = new El("body");
root.append(head, body);
const bar = new El("div");
bar.setAttribute("data-testid", "dev-build-bar");
const left = new El("span");
left.className = "dev-build-bar-left";
const setup = new El("button");
setup.className = "dev-build-bar-annotate-setup";
setup.setAttribute("data-wgse-annotate-setup", "1");
const right = new El("span");
right.className = "dev-build-bar-right";
bar.append(left, setup, right);
body.append(bar);

const document = {
  readyState: "complete",
  documentElement: root,
  head,
  body,
  createElement: (tag) => new El(tag),
  createTextNode: (t) => ({ nodeType: 3, textContent: t }),
  getElementById: (id) => head.children.find((c) => c.id === id) ?? null,
  querySelector: (sel) => root.querySelector(sel),
  querySelectorAll: (sel) => root.querySelectorAll(sel),
  addEventListener: () => {},
};
class MutationObserver { observe() {} disconnect() {} }
const window = {
  addEventListener: () => {},
};
const sandbox = {
  window,
  document,
  Element: El,
  MutationObserver,
  fetch: async () => ({ ok: true, json: async () => ({ sink: "auto", target: null, items: [] }) }),
  setTimeout,
  clearTimeout,
};
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), sandbox);
const controls = bar.querySelector(".wgse-ann-bar-controls");
console.log(JSON.stringify({
  installed: Boolean(window.__wgseAnnotateInstalled),
  init: Boolean(window.__WGSE_DEV_ANNOTATE_INIT__),
  setupHidden: setup.hidden,
  setupDisplay: setup.style.display,
  controlsAttr: controls ? controls.getAttribute("data-wgse-annotate-ui") : null,
  order: bar.children.map((c) => c.className),
  btnCount: bar.querySelectorAll(".wgse-ann-bar-btn").length,
}));
"""
    proc = subprocess.run(
        [node_bin, "-e", harness, str(ui_script_path)],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    result = json.loads(proc.stdout)
    assert result["installed"] is True
    assert result["init"] is True
    assert result["setupHidden"] is True
    assert result["setupDisplay"] == "none"
    assert result["controlsAttr"] == "1"
    assert result["order"] == [
        "dev-build-bar-left",
        "wgse-ann-bar-controls",
        "dev-build-bar-annotate-setup",
        "dev-build-bar-right",
    ]
    assert result["btnCount"] == 2


@pytest.mark.parametrize(
    ("headers", "status", "error"),
    [
        (
            {"Host": "evil.example:8781", "Content-Type": "application/json"},
            403,
            "forbidden Host header",
        ),
        (
            {"Content-Type": "application/json"},
            403,
            "missing or ambiguous Origin header for state change",
        ),
        (
            {"Origin": "https://example.org:8443", "Content-Type": "text/plain"},
            415,
            "Content-Type: application/json required",
        ),
    ],
)
def test_early_rejection_survives_body_arriving_after_response_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, headers, status, error
) -> None:
    headers_sent = threading.Event()
    body_sent = threading.Event()
    closed = threading.Event()
    unread_at_close = []
    end_headers = proxy.DevAnnotateHandler.end_headers
    shutdown_request = proxy.DevAnnotateServer.shutdown_request

    def synchronized_headers(handler):
        end_headers(handler)
        headers_sent.set()
        assert body_sent.wait(5)

    def record_close(server, request):
        request.setblocking(False)
        try:
            unread_at_close.append(request.recv(65536, socket.MSG_PEEK))
        except BlockingIOError:
            unread_at_close.append(b"")
        finally:
            shutdown_request(server, request)
            closed.set()

    monkeypatch.setattr(proxy.DevAnnotateHandler, "end_headers", synchronized_headers)
    monkeypatch.setattr(proxy.DevAnnotateServer, "shutdown_request", record_close)
    with _running_proxy(tmp_path, allowed_origins=("https://example.org:8443",)) as (
        addr,
        _upstream,
        state,
        _queue,
    ):
        conn = http.client.HTTPConnection(*addr, timeout=5)
        try:
            body = b'{"note":"not accepted"}'
            conn.putrequest("POST", "/__dev/annotations", skip_host="Host" in headers)
            conn.putheader("Content-Length", str(len(body)))
            for name, value in headers.items():
                conn.putheader(name, value)
            conn.endheaders()
            assert headers_sent.wait(5)
            conn.send(body)
            assert conn.sock is not None
            conn.sock.shutdown(socket.SHUT_WR)
            body_sent.set()
            assert closed.wait(5)
            # Contract: unread TCP data at close can discard the response on
            # Windows. Check the cause even when this kernel keeps the response.
            assert unread_at_close == [b""]
            response = conn.getresponse()
            assert response.status == status
            assert response.getheader("Connection") == "close"
            assert json.loads(response.read()) == {"error": error}
            assert state.request_count == 0
        finally:
            body_sent.set()
            conn.close()


def test_early_rejection_drain_has_one_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handler = proxy.DevAnnotateHandler.__new__(proxy.DevAnnotateHandler)
    timeouts = []
    reads = []
    shutdowns = []

    class Connection:
        def shutdown(self, direction):
            shutdowns.append(direction)

        def settimeout(self, seconds):
            timeouts.append(seconds)

    class Trickle:
        def read1(self, size):
            reads.append(size)
            return b"x"

    handler.connection = Connection()
    handler.rfile = Trickle()
    clock = iter([100, 100, 100.4, 100.8, 101])
    monkeypatch.setattr(proxy.time, "monotonic", lambda: next(clock))
    handler._drain_rejected_request()
    assert shutdowns == [socket.SHUT_WR]
    assert timeouts == pytest.approx([1, 0.6, 0.2])
    assert reads == [65536, 65535, 65534]


@pytest.mark.parametrize("ending", ["overflow", "timeout", "reset"])
def test_early_rejection_drain_is_bounded(ending: str) -> None:
    handler = proxy.DevAnnotateHandler.__new__(proxy.DevAnnotateHandler)
    reads = []

    class Connection:
        def shutdown(self, direction):
            assert direction == socket.SHUT_WR

        def settimeout(self, seconds):
            assert 0 < seconds <= 1

    class Incoming:
        def read1(self, size):
            reads.append(size)
            if ending == "timeout":
                raise TimeoutError("client never closes")
            if ending == "reset":
                raise ConnectionResetError("client reset")
            return b"x" * size

    handler.connection = Connection()
    handler.rfile = Incoming()
    handler._drain_rejected_request()
    assert reads == [65536]


def test_early_rejection_drain_does_not_block_requests_or_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    draining = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    drain = proxy.DevAnnotateHandler._drain_rejected_request

    def delayed_drain(handler):
        assert threading.current_thread() is not threading.main_thread()
        draining.set()
        try:
            assert release.wait(5)
            drain(handler)
        finally:
            finished.set()

    monkeypatch.setattr(
        proxy.DevAnnotateHandler, "_drain_rejected_request", delayed_drain
    )
    try:
        with _running_proxy(tmp_path) as (addr, _upstream, _state, _queue):
            status, _, _ = _http_request(addr, "POST", "/__dev/annotations", body=b"{}")
            assert status == 403
            assert draining.wait(5)
            status, _, _ = _http_request(addr, "GET", "/__dev/annotations")
            assert status == 200
            assert not finished.is_set()
        assert not finished.is_set()
    finally:
        release.set()
        assert finished.wait(5)


def test_bodyless_annotation_404_preserves_keep_alive(tmp_path: Path) -> None:
    with _running_proxy(tmp_path) as (addr, _upstream, state, _queue):
        conn = http.client.HTTPConnection(*addr, timeout=5)
        try:
            conn.request(
                "DELETE",
                "/__dev/annotations/missing",
                headers=_trusted_json_headers(addr),
            )
            connection = conn.sock
            response = conn.getresponse()
            assert response.status == 404
            assert response.getheader("Connection") is None
            assert json.loads(response.read()) == {"error": "annotation not found"}
            assert conn.sock is connection
            conn.request("GET", "/__dev/annotations")
            response = conn.getresponse()
            assert response.status == 200
            assert json.loads(response.read())["items"] == []
            assert conn.sock is connection
            assert state.request_count == 0
        finally:
            conn.close()


def test_command_sink_rejects_malformed_quotes_at_construction(tmp_path):
    with pytest.raises(ValueError, match="quotation"):
        proxy.CommandSink(
            tmp_path, tmp_path / "queue.json", sink_command='echo "unterminated'
        )


def test_head_error_sender_does_not_write_body():
    import io

    handler = object.__new__(proxy.DevAnnotateHandler)
    handler.command = "HEAD"
    handler._body_consumed = True
    handler.wfile = io.BytesIO()
    handler.send_response = lambda *a: None
    handler.send_header = lambda *a: None
    handler.end_headers = lambda: None
    handler._send_json(405, {"error": "method not allowed"})
    assert handler.wfile.getvalue() == b""


def test_done_concurrent_deletion_returns_not_found():
    from types import SimpleNamespace

    handler = object.__new__(proxy.DevAnnotateHandler)
    handler.server = SimpleNamespace(
        store=SimpleNamespace(
            get_item=lambda _: {"status": "queued"}, update_item=lambda *a: None
        )
    )
    handler._validate_mutation_csrf = lambda: True
    handler._read_json_body = lambda _: {"action": "done"}
    responses = []
    handler._send_json = lambda status, body: responses.append((status, body))
    handler._handle_annotation_item("PATCH", "ann-1")
    assert responses == [(404, {"error": "annotation not found"})]


@pytest.mark.parametrize("known_length", [True, False])
def test_large_html_relay_reads_bounded_chunks(monkeypatch, known_length):
    import io
    from types import SimpleNamespace

    monkeypatch.setattr(proxy, "MAX_HTML_INJECT_BYTES", 32)
    body = b"<html>" + b"x" * 100

    class Response(io.BytesIO):
        status = 200
        reason = "OK"

        def getheaders(self):
            return [
                ("Content-Type", "text/html"),
                *([("Content-Length", str(len(body)))] if known_length else []),
            ]

        def getheader(self, name):
            return dict(self.getheaders()).get(name)

        def read(self, size=-1):
            assert 0 <= size <= 33, "unbounded HTML read"
            return super().read(size)

    handler = object.__new__(proxy.DevAnnotateHandler)
    handler.server = SimpleNamespace(upstream=None)
    handler.wfile = io.BytesIO()
    handler.send_response = lambda *a: None
    handler.send_header = lambda *a: None
    handler.end_headers = lambda: None
    handler._relay_upstream_response("GET", None, Response(body))
    wire = handler.wfile.getvalue()
    if known_length:
        assert wire == body
    else:
        decoded = b""
        stream = io.BytesIO(wire)
        while size := int(stream.readline().strip(), 16):
            decoded += stream.read(size)
            assert stream.read(2) == b"\r\n"
        assert decoded == body


def test_truncated_html_is_not_relayed_as_complete():
    import io
    from types import SimpleNamespace

    class Response(io.BytesIO):
        status = 200
        reason = "OK"

        def getheaders(self):
            return [("Content-Type", "text/html"), ("Content-Length", "100")]

        def getheader(self, name):
            return dict(self.getheaders()).get(name)

    handler = object.__new__(proxy.DevAnnotateHandler)
    handler.server = SimpleNamespace(upstream=None)
    handler.wfile = io.BytesIO()
    handler.send_response = lambda *a: None
    handler.send_header = lambda *a: None
    handler.end_headers = lambda: None
    with pytest.raises(http.client.IncompleteRead):
        handler._relay_upstream_response("GET", None, Response(b"<html>truncated"))
    assert handler.wfile.getvalue() == b""


def test_proxy_bind_failure_closes_upstream(tmp_path, monkeypatch):
    from dataclasses import replace

    upstream = []
    real_server = http.server.ThreadingHTTPServer
    real_proxy = proxy.create_proxy_server

    def record_server(*args, **kwargs):
        server = real_server(*args, **kwargs)
        upstream.append(server)
        return server

    def occupied_proxy(config, **kwargs):
        host, port = upstream[0].server_address
        return real_proxy(replace(config, listen=f"{host}:{port}"), **kwargs)

    monkeypatch.setattr(http.server, "ThreadingHTTPServer", record_server)
    monkeypatch.setattr(proxy, "create_proxy_server", occupied_proxy)
    monkeypatch.setattr(proxy.DevAnnotateServer, "allow_reuse_address", False)
    try:
        with pytest.raises(OSError):
            with _running_proxy(tmp_path):
                pytest.fail("proxy bound an occupied port")
        assert upstream[0].fileno() == -1
    finally:
        upstream[0].shutdown()
        upstream[0].server_close()

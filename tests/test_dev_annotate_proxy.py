"""Unit and local-HTTP integration tests for scripts/dev_annotate_proxy.py."""

from __future__ import annotations

import gzip
import http.client
import http.server
import json
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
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
        self.last_headers: dict[str, str] = {}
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
            state.last_headers = {k.lower(): v for k, v in self.headers.items()}
            length = int(self.headers.get("Content-Length") or "0")
            state.last_body = self.rfile.read(length) if length > 0 else b""

        def do_GET(self) -> None:
            self._record_request()
            if self.path == "/":
                body = b"<!doctype html><html><body><h1>Dev UI</h1></body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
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
    upstream_thread.start()

    queue_path = tmp_path / "out" / "dev-annotations" / "queue.jsonl"
    config = proxy.ProxyConfig(
        listen="127.0.0.1:0",
        upstream=f"http://{u_host}:{u_port}",
        repo=tmp_path,
        queue=queue_path,
        sink=sink_name,
    )
    proxy_server = proxy.create_proxy_server(config, sink=sink)
    p_host = str(proxy_server.server_address[0])
    p_port = int(proxy_server.server_address[1])
    proxy_thread = threading.Thread(
        target=proxy_server.serve_forever,
        kwargs={"poll_interval": 0.05},
        daemon=True,
    )
    proxy_thread.start()
    try:
        yield (p_host, p_port), (u_host, u_port), state, queue_path
    finally:
        proxy_server.shutdown()
        proxy_server.server_close()
        upstream_server.shutdown()
        upstream_server.server_close()
        proxy_thread.join(timeout=3.0)
        upstream_thread.join(timeout=3.0)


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


class _RecordingSink:
    name = "fake-agent"

    def __init__(self, *, online: bool = True, fail_deliver: bool = False) -> None:
        self.online = online
        self.fail_deliver = fail_deliver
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


def test_toml_config_loading_and_validation(tmp_path: Path) -> None:
    cfg = tmp_path / "proxy.toml"
    cfg.write_text(
        '[dev_annotate]\nlisten = "127.0.0.1:9999"\n'
        'upstream = "http://127.0.0.1:9000"\nsink = "queue"\n',
        encoding="utf-8",
    )
    loaded = proxy.load_toml_config(cfg)
    assert loaded == {
        "listen": "127.0.0.1:9999",
        "upstream": "http://127.0.0.1:9000",
        "sink": "queue",
    }

    bad = tmp_path / "bad.toml"
    bad.write_text('unknown_key = "nope"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="unknown config key"):
        proxy.load_toml_config(bad)


def test_proxy_html_injection_gzip_and_passthrough(tmp_path: Path) -> None:
    with _running_proxy(tmp_path) as (proxy_addr, upstream_addr, _state, _queue):
        # Plain 200 HTML gets script injected right before </body>.
        status, headers, body = _http_request(proxy_addr, "GET", "/")
        assert status == 200
        assert body == (
            b"<!doctype html><html><body><h1>Dev UI</h1>"
            b'<script defer src="/__dev/annotate.js"></script></body></html>'
        )
        assert headers["content-length"] == str(len(body))

        # Gzipped 200 HTML is decompressed, injected, and Content-Encoding stripped.
        status, headers, body = _http_request(proxy_addr, "GET", "/gzip")
        assert status == 200
        assert "content-encoding" not in headers
        assert b'<script defer src="/__dev/annotate.js"></script></BODY>' in body
        assert headers["content-length"] == str(len(body))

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

        # Binary and JSON responses pass through untouched, with rewritten Host/Origin/Referer.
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


def test_annotations_rest_endpoints_and_offline_fallback(tmp_path: Path) -> None:
    fake_sink = _RecordingSink(online=True)
    with _running_proxy(tmp_path, sink=fake_sink) as (
        proxy_addr,
        _upstream,
        _state,
        queue_path,
    ):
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
                "url": "http://127.0.0.1:8781/library",
                "pathname": "/library",
                "selector": "button#refresh",
                "note": "Tighten spacing around the refresh button",
                "mode": "execute",
            }
        ).encode("utf-8")
        status, _h, body = _http_request(
            proxy_addr,
            "POST",
            "/__dev/annotations",
            body=payload,
            headers={"Content-Type": "application/json"},
        )
        assert status == 201
        created = json.loads(body.decode("utf-8"))
        item_id = created["item"]["id"]
        assert created["item"]["status"] == "sent"
        assert created["item"]["delivered_to"] == "sess-42"
        assert created["item"]["delivered_to_name"] == "agent-main"
        assert len(fake_sink.delivered) == 1
        assert queue_path.is_file()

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
            proxy_addr,
            "POST",
            "/__dev/annotations",
            body=todo_payload,
            headers={"Content-Type": "application/json"},
        )
        assert status == 201
        todo_id = json.loads(body.decode("utf-8"))["item"]["id"]
        assert json.loads(body.decode("utf-8"))["item"]["status"] == "queued"
        assert len(fake_sink.delivered) == 1

        # When sink goes offline, execute mode falls back cleanly to status=queued.
        fake_sink.online = False
        status, _h, body = _http_request(
            proxy_addr,
            "POST",
            "/__dev/annotations",
            body=payload,
            headers={"Content-Type": "application/json"},
        )
        assert status == 201
        offline_item = json.loads(body.decode("utf-8"))["item"]
        assert offline_item["status"] == "queued"

        # PATCH send while offline returns 503.
        status, _h, _body = _http_request(
            proxy_addr,
            "PATCH",
            f"/__dev/annotations/{todo_id}",
            body=json.dumps({"action": "send"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        assert status == 503

        # Bring sink back online and PATCH send succeeds.
        fake_sink.online = True
        status, _h, body = _http_request(
            proxy_addr,
            "PATCH",
            f"/__dev/annotations/{todo_id}",
            body=json.dumps({"action": "send"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        assert status == 200
        assert json.loads(body.decode("utf-8"))["item"]["status"] == "sent"

        # PATCH done marks item done.
        status, _h, body = _http_request(
            proxy_addr,
            "PATCH",
            f"/__dev/annotations/{item_id}",
            body=json.dumps({"action": "done"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        assert status == 200
        assert json.loads(body.decode("utf-8"))["item"]["status"] == "done"

        # DELETE removes item, and repeating DELETE returns 404.
        status, _h, _body = _http_request(
            proxy_addr, "DELETE", f"/__dev/annotations/{item_id}"
        )
        assert status == 200
        status, _h, _body = _http_request(
            proxy_addr, "DELETE", f"/__dev/annotations/{item_id}"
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


def test_claude_tmux_sink_discovery_and_delivery(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    other = tmp_path / "other"
    other.mkdir()

    calls: list[list[str]] = []
    loaded_text: list[str] = []
    temp_paths_seen: list[Path] = []

    def fake_runner(
        argv: list[str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        subcmd = argv[1]
        if subcmd == "list-panes":
            return _completed(
                stdout=(
                    f"%1\twork:0.0\tbash\t{repo}\tbash\n"
                    f"%2\twork:0.1\tclaude\t{other}\tClaude Code\n"
                    f"%3\twork:0.2\tclaude\t{repo}\tClaude Code\n"
                )
            )
        if subcmd == "load-buffer":
            buf_file = Path(argv[-1])
            temp_paths_seen.append(buf_file)
            loaded_text.append(buf_file.read_text(encoding="utf-8"))
            return _completed()
        if subcmd in {"paste-buffer", "send-keys"}:
            return _completed()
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
    assert subcommands == ["list-panes", "load-buffer", "paste-buffer", "send-keys"]
    assert "%3" in calls[-2]
    assert calls[-1][-1] == "Enter"


def test_claude_print_sink_spawns_background_process(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    spawned: list[tuple[list[str], dict[str, Any]]] = []

    class _FakeProc:
        pid = 43210

    def fake_spawner(argv: list[str], **kwargs: Any) -> _FakeProc:
        spawned.append((list(argv), dict(kwargs)))
        return _FakeProc()

    sink = proxy.ClaudePrintSink(
        repo,
        claude_flags="--permission-mode acceptEdits",
        which=lambda name: "/usr/local/bin/claude" if name == "claude" else None,
        spawner=fake_spawner,
    )
    target = sink.discover()
    assert target is not None and target.kind == "claude-print"

    result = sink.deliver({"id": "ann-bg"}, "Inspect footer bar")
    assert result.delivered is True
    assert result.target is not None and result.target.id == "pid:43210"
    argv, kwargs = spawned[0]
    assert argv[0] == "/usr/local/bin/claude"
    assert "--permission-mode" in argv and "acceptEdits" in argv
    assert "-p" in argv and "Inspect footer bar" in argv
    assert kwargs["cwd"] == str(repo)
    assert kwargs["start_new_session"] is True


def test_command_sink_delivers_json_and_prompt_on_stdin(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    capture_file = tmp_path / "captured.json"
    helper_script = tmp_path / "sink_echo.py"
    helper_script.write_text(
        "import pathlib, sys\n"
        f"pathlib.Path({str(capture_file)!r}).write_text(sys.stdin.read(), encoding='utf-8')\n",
        encoding="utf-8",
    )
    sink = proxy.CommandSink(
        repo,
        tmp_path / "queue.jsonl",
        sink_command=f"{sys.executable} {helper_script}",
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
    # Falls through offline pi-intercom to live claude-tmux.
    target = auto.discover()
    assert target is not None and target.kind == "claude-tmux"
    res = auto.deliver({"id": "ann-auto-1"}, "Try tmux")
    assert res.delivered is True
    assert len(tmux_sink.delivered) == 1

    # When both are offline, auto returns target=None and falls back to queue.
    tmux_sink.online = False
    assert auto.discover() is None
    res_offline = auto.deliver({"id": "ann-auto-2"}, "Queue me")
    assert res_offline.delivered is False
    assert "queue" in res_offline.error.lower()


def test_claude_tmux_explicit_target_and_pi_cli_override(tmp_path: Path) -> None:
    def fake_tmux(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert argv[1] == "display-message"
        assert "dev:1.0" in argv
        return _completed(stdout=f"%9\tdev:1.0\tclaude\t{tmp_path}\tClaude\n")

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

"""Regression coverage for transient failures in the CI URL audit (#1692)."""

import json
import secrets
import socket
import struct
import subprocess
import sys
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from ftplib import error_perm
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from ssl import SSLCertVerificationError, SSLEOFError
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.error import HTTPError, URLError

import pytest

from scripts import check_remote_resources as checks
from tests.http_server import DownloadHTTPServer

CI_POLICY = True


@dataclass(frozen=True)
class Reply:
    status: int | None = 206
    retry_after: str | None = None
    length: int | None = 1
    body: bytes = b"x"
    chunked: bool = False
    content_range: str | None = None


Endpoint = tuple[str, list[Reply], list[str]]


@pytest.fixture
def endpoint() -> Iterator[Endpoint]:
    path = f"/{secrets.token_hex(8)}/resource"
    replies: list[Reply] = []
    requests: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            if self.path != path:
                self.send_error(404)
                return
            requests.append(self.path)
            reply = replies.pop(0) if replies else Reply()
            if reply.status is None:
                # Abort the connection with a reset rather than a graceful EOF.
                linger = struct.pack("HH" if sys.platform == "win32" else "ii", 1, 0)
                self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
                self.connection.close()
                return
            self.send_response(reply.status)
            if reply.retry_after is not None:
                self.send_header("Retry-After", reply.retry_after)
            if reply.chunked:
                self.send_header("Transfer-Encoding", "chunked")
            if reply.length is not None:
                self.send_header("Content-Length", str(reply.length))
            if reply.content_range is not None:
                self.send_header("Content-Range", reply.content_range)
            self.end_headers()
            self.wfile.write(reply.body)

    with DownloadHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(
            target=server.serve_forever, args=(0.01,), daemon=True
        )
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}{path}", replies, requests
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize(
    ("replies_to_send", "expected_delays", "result"),
    [
        ([Reply(503)], [5], 0),
        ([Reply(429, "12"), Reply(502, "Thu, 01 Jan 1970 00:00:30 GMT")], [12, 30], 0),
        ([Reply(404, "12")], [], 1),
        ([Reply(410)], [], 1),
        ([Reply(None)] * 4, [5, 20], 1),
    ],
    ids=["recovered", "retry-after", "not-found", "gone", "persistent-reset"],
)
def test_1692_url_audit_retries_only_transient_failures(
    endpoint: Endpoint,
    replies_to_send: list[Reply],
    expected_delays: list[float],
    result: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    url, replies, requests = endpoint
    replies.extend(replies_to_send)
    slept: list[float] = []
    monkeypatch.setattr(
        checks, "time", SimpleNamespace(sleep=slept.append, time=lambda: 0)
    )
    monkeypatch.setattr(checks, "snapshot", lambda _: {url: {}})

    assert checks.main(["--out", str(tmp_path / "urls.json")]) == result

    attempts = len(expected_delays) + 1
    assert len(requests) == attempts
    assert slept == expected_delays
    output = capsys.readouterr().out
    if result:
        assert f"FAILED {url}" in output
    else:
        assert f"OK {url} (after {attempts} attempts)" in output


@pytest.mark.parametrize(
    "reply",
    [
        Reply(body=b""),
        Reply(length=None, body=b"", chunked=True),
        Reply(length=None, body=b"", content_range="bytes 0-0/2"),
    ],
    ids=["content-length", "chunked", "content-range"],
)
def test_1692_closed_connection_before_first_byte_recovers(
    endpoint: Endpoint, monkeypatch: pytest.MonkeyPatch, reply: Reply
) -> None:
    url, replies, requests = endpoint
    replies.append(reply)
    slept: list[float] = []
    monkeypatch.setattr(checks, "time", SimpleNamespace(sleep=slept.append))

    assert checks.check_url(url, {}) == 2
    assert len(requests) == 2
    assert slept == [5]


@pytest.mark.parametrize(
    ("reply", "failure"),
    [
        (Reply(202, body=b""), "HTTP 202"),
        (Reply(length=0, body=b""), "empty response"),
        (Reply(503, "1000000000000"), "Retry-After"),
    ],
)
def test_1692_definitive_response_or_excessive_retry_after_fails_immediately(
    endpoint: Endpoint, monkeypatch: pytest.MonkeyPatch, reply: Reply, failure: str
) -> None:
    url, replies, requests = endpoint
    replies.append(reply)
    slept: list[float] = []
    monkeypatch.setattr(checks, "time", SimpleNamespace(sleep=slept.append))

    with pytest.raises(ValueError, match=failure):
        checks.check_url(url, {})
    assert len(requests) == 1
    assert not slept


@pytest.mark.parametrize(
    ("reason", "expected_delays"),
    [
        (SSLEOFError("closed during TLS handshake"), [5, 20]),
        (SSLCertVerificationError("untrusted certificate"), []),
    ],
)
def test_1692_tls_disconnect_retries_but_certificate_failure_does_not(
    reason: OSError, expected_delays: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    slept: list[float] = []
    monkeypatch.setattr(checks, "time", SimpleNamespace(sleep=slept.append))
    monkeypatch.setattr(checks, "urlopen", Mock(side_effect=URLError(reason)))

    with pytest.raises(URLError):
        checks.check_url("https://127.0.0.1:1/resource", {})
    assert slept == expected_delays


@pytest.mark.parametrize(
    ("reason", "ftp", "expected_delays"),
    [
        (socket.gaierror(socket.EAI_AGAIN, "temporary DNS failure"), False, [5, 20]),
        (socket.gaierror(socket.EAI_NONAME, "unknown host"), False, []),
        (ConnectionRefusedError("connection refused"), True, [5, 20]),
        (EOFError(), True, [5, 20]),
        (error_perm("550 File unavailable"), True, []),
    ],
)
def test_1692_only_temporary_dns_and_ftp_transport_failures_retry(
    reason: Exception,
    ftp: bool,
    expected_delays: list[float],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slept: list[float] = []
    monkeypatch.setattr(checks, "time", SimpleNamespace(sleep=slept.append))
    error = URLError(f"ftp error: {reason}" if ftp else reason)
    if ftp:
        error.__cause__ = reason
    monkeypatch.setattr(checks, "urlopen", Mock(side_effect=error))

    scheme = "ftp" if ftp else "https"
    with pytest.raises(URLError):
        checks.check_url(f"{scheme}://127.0.0.1:1/resource", {})
    assert slept == expected_delays


MIRROR_URL = "https://github.com/example/resources/releases/download/v1/asset"
MIRROR_PIN = {"sha256": "abc", "size": 1}


@pytest.fixture
def metadata_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[Mock, Mock, list[float]]]:
    response = Mock(status=206)
    response.read.return_value = b"x"
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    transport = Mock(return_value=response)
    api = Mock()
    sleeps: list[float] = []
    checks.github_assets.cache_clear()
    monkeypatch.setattr(checks, "urlopen", transport)
    monkeypatch.setattr(checks.subprocess, "check_output", api)
    monkeypatch.setattr(
        checks, "time", SimpleNamespace(sleep=sleeps.append, time=lambda: 0)
    )
    yield transport, api, sleeps
    checks.github_assets.cache_clear()


def metadata_reply(
    data: object, status: int = 200, retry_after: str | None = None
) -> str:
    headers = f"Retry-After: {retry_after}\n" if retry_after is not None else ""
    return f"HTTP/2.0 {status} Synthetic\n{headers}\n{json.dumps(data)}\n"


def metadata_success(command: list[str], **kwargs: object) -> str:
    if "--paginate" in command:
        pages = [
            [{"name": "other"}],
            [{"name": "asset", "digest": "sha256:abc", "size": 1}],
        ]
        if "--include" in command:
            return "".join(metadata_reply(page) for page in pages)
        return json.dumps(pages)
    return metadata_reply({"id": 123}) if "--include" in command else "123\n"


@pytest.mark.parametrize("stage", ["release", "assets"])
def test_3292_metadata_transient_failure_recovers(
    stage: str,
    metadata_transport: tuple[Mock, Mock, list[float]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    transport, api, sleeps = metadata_transport
    failures = [stage]

    def request(command: list[str], **kwargs: object) -> str:
        current = "assets" if "--paginate" in command else "release"
        if failures and failures[0] == current:
            failures.pop()
            raise subprocess.CalledProcessError(
                1,
                command,
                output=metadata_reply({}, 503, "12"),
                stderr="synthetic secret",
            )
        return metadata_success(command, **kwargs)

    api.side_effect = request
    monkeypatch.setattr(checks, "snapshot", lambda _: {MIRROR_URL: MIRROR_PIN})
    assert checks.main(["--out", str(tmp_path / "urls.json")]) == 0
    assert transport.call_count == 1
    assert sleeps == [12]
    output = capsys.readouterr().out
    assert "after 2 attempts" in output
    assert "synthetic secret" not in output
    calls = api.call_count
    assert checks.check_url(MIRROR_URL, MIRROR_PIN) == 1
    assert api.call_count == calls  # Successful inventory is still cached.


@pytest.mark.parametrize("transport_failures", [0, 1, 2])
@pytest.mark.parametrize("metadata_failures", [1, 2, 3])
def test_3292_transport_and_metadata_share_attempt_budget(
    transport_failures: int,
    metadata_failures: int,
    metadata_transport: tuple[Mock, Mock, list[float]],
) -> None:
    transport, api, sleeps = metadata_transport
    transport.side_effect = [
        URLError(ConnectionRefusedError())
    ] * transport_failures + [transport.return_value]
    failure = subprocess.CalledProcessError(
        1, ["gh", "api"], output=metadata_reply({}, 502)
    )
    api.side_effect = [failure] * metadata_failures + [
        metadata_reply({"id": 123}),
        metadata_reply([{"name": "asset", "digest": "sha256:abc", "size": 1}]),
    ]
    if transport_failures + metadata_failures < 3:
        assert (
            checks.check_url(MIRROR_URL, MIRROR_PIN)
            == transport_failures + metadata_failures + 1
        )
    else:
        with pytest.raises(HTTPError, match="502"):
            checks.check_url(MIRROR_URL, MIRROR_PIN)
        assert api.call_count == 3 - transport_failures
    assert transport.call_count == transport_failures + 1
    assert sleeps == [5, 20][: transport_failures + metadata_failures]


@pytest.mark.parametrize(
    ("output", "delays", "recovers"),
    [
        (metadata_reply({}, 429, "Thu, 01 Jan 1970 00:00:30 GMT"), [30], True),
        (metadata_reply([], 200) + metadata_reply({}, 503, "120"), [120], True),
        (metadata_reply({}, 503, "121"), [], False),
        (metadata_reply({}, 404), [], False),
        (metadata_reply({}, 403), [], False),
        ("", [], False),
        ("not an HTTP response", [], False),
        (metadata_reply({"message": "HTTP/2.0 503\nRetry-After: 12\n\n"}), [], False),
    ],
    ids=[
        "date",
        "later-page",
        "excessive-delay",
        "not-found",
        "forbidden",
        "no-status",
        "malformed",
        "body-not-status",
    ],
)
def test_3292_only_framed_transient_metadata_status_retries(
    output: str,
    delays: list[float],
    recovers: bool,
    metadata_transport: tuple[Mock, Mock, list[float]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    transport, api, sleeps = metadata_transport
    api.side_effect = [
        subprocess.CalledProcessError(
            1, ["gh", "api"], output=output, stderr="sensitive stderr HTTP 503"
        ),
        metadata_reply({"id": 123}),
        metadata_reply([{"name": "asset", "digest": "sha256:abc", "size": 1}]),
    ]
    if recovers:
        assert checks.check_url(MIRROR_URL, MIRROR_PIN) == 2
    else:
        with pytest.raises((ValueError, HTTPError)) as error:
            checks.check_url(MIRROR_URL, MIRROR_PIN)
        assert "sensitive" not in str(error.value)
        assert api.call_count == 1
    assert transport.call_count == 1
    assert sleeps == delays
    assert "sensitive" not in capsys.readouterr().err


@pytest.mark.parametrize(
    "replies",
    [
        [metadata_reply({})],
        [metadata_reply({"id": "not-an-id"})],
        [metadata_reply([])],
        ["HTTP/2.0 200 OK\n\nnot-json"],
        [metadata_reply({"id": 123}), metadata_reply({})],
        [metadata_reply({"id": 123}), metadata_reply([{}])],
        [metadata_reply({"id": 123}), metadata_reply([])],
        [
            metadata_reply({"id": 123}),
            metadata_reply([{"name": "asset", "digest": "wrong", "size": 1}]),
        ],
        [
            metadata_reply({"id": 123}),
            metadata_reply([{"name": "asset", "digest": "sha256:abc", "size": 2}]),
        ],
    ],
    ids=[
        "missing-id",
        "invalid-id",
        "invalid-release",
        "invalid-json",
        "invalid-page",
        "missing-name",
        "missing-asset",
        "digest",
        "size",
    ],
)
def test_3292_invalid_metadata_and_integrity_fail_without_retry(
    replies: list[str], metadata_transport: tuple[Mock, Mock, list[float]]
) -> None:
    transport, api, sleeps = metadata_transport
    api.side_effect = replies
    with pytest.raises(ValueError):
        checks.check_url(MIRROR_URL, MIRROR_PIN)
    assert api.call_count == len(replies)
    assert transport.call_count == 1
    assert sleeps == []


def test_3292_exhausted_release_fails_later_assets_without_more_metadata_retries(
    metadata_transport: tuple[Mock, Mock, list[float]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    transport, api, sleeps = metadata_transport
    api.side_effect = subprocess.CalledProcessError(
        1, ["gh", "api"], output=metadata_reply({}, 503)
    )
    monkeypatch.setattr(
        checks,
        "snapshot",
        lambda _: {MIRROR_URL: MIRROR_PIN, MIRROR_URL + "-other": MIRROR_PIN},
    )
    for run in range(2):
        assert checks.main(["--out", str(tmp_path / f"urls-{run}.json")]) == 1
        assert api.call_count == 3 * (run + 1)
        assert transport.call_count == 2 * (run + 1)
        assert sleeps == [5, 20] * (run + 1)
        output = capsys.readouterr().out
        assert "Checked 2 URLs; 2 failures." in output
        assert "metadata unavailable earlier in this audit" in output


@pytest.mark.parametrize(
    "timeout_first", [False, True], ids=["over-cap", "timeout-then-over-cap"]
)
def test_3292_over_cap_metadata_fails_later_assets_without_more_requests(
    timeout_first: bool,
    metadata_transport: tuple[Mock, Mock, list[float]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    transport, api, sleeps = metadata_transport
    over_cap = subprocess.CalledProcessError(
        1, ["gh", "api"], output=metadata_reply({}, 503, "121")
    )
    errors: list[Exception] = [over_cap]
    if timeout_first:
        errors.insert(0, subprocess.TimeoutExpired(["gh", "api"], 60))
    api.side_effect = errors * 2
    monkeypatch.setattr(
        checks,
        "snapshot",
        lambda _: {MIRROR_URL: MIRROR_PIN, MIRROR_URL + "-other": MIRROR_PIN},
    )

    assert checks.main(["--out", str(tmp_path / "urls.json")]) == 1
    assert api.call_count == len(errors)
    assert transport.call_count == 2
    assert sleeps == ([5] if timeout_first else [])
    output = capsys.readouterr().out
    assert "Retry-After exceeds 120s" in output
    assert "metadata unavailable earlier in this audit" in output
    assert "Checked 2 URLs; 2 failures." in output


def test_3292_over_cap_transport_does_not_mark_release_unavailable(
    metadata_transport: tuple[Mock, Mock, list[float]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    transport, api, sleeps = metadata_transport
    transport.side_effect = [
        HTTPError(
            MIRROR_URL + "-other", 503, "unavailable", {"Retry-After": "121"}, None
        ),
        transport.return_value,
    ]
    api.side_effect = metadata_success
    monkeypatch.setattr(
        checks,
        "snapshot",
        lambda _: {MIRROR_URL + "-other": MIRROR_PIN, MIRROR_URL: MIRROR_PIN},
    )

    assert checks.main(["--out", str(tmp_path / "urls.json")]) == 1
    assert api.call_count == 2
    assert transport.call_count == 2
    assert sleeps == []
    output = capsys.readouterr().out
    assert f"OK {MIRROR_URL}\n" in output
    assert "Checked 2 URLs; 1 failures." in output


def test_3292_metadata_timeout_uses_same_retry_budget(
    metadata_transport: tuple[Mock, Mock, list[float]],
) -> None:
    transport, api, sleeps = metadata_transport
    api.side_effect = subprocess.TimeoutExpired(
        ["gh", "api"], 60, output="secret-body", stderr="secret-error"
    )
    with pytest.raises(
        TimeoutError, match="GitHub metadata request timed out"
    ) as error:
        checks.check_url(MIRROR_URL, MIRROR_PIN)
    assert "secret" not in str(error.value)
    assert api.call_count == 3
    assert transport.call_count == 1
    assert sleeps == [5, 20]


@pytest.mark.parametrize(
    "mode", ["pages", "later-page", "html-502", "redaction", "statusless"]
)
def test_3292_real_child_metadata_framing_and_main_redaction(
    mode: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
) -> None:
    response = Mock(status=206)
    response.read.return_value = b"x"
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    transport = Mock(return_value=response)
    sleeps: list[float] = []
    asset_calls = []
    real_check_output = subprocess.check_output

    def child(command: list[str], **kwargs: object) -> str:
        paginated = "--paginate" in command
        if paginated:
            asset_calls.append(command)
        output = metadata_reply({"id": 123})
        code = 0
        if paginated:
            output = metadata_reply([{"name": "other"}])
            if mode == "pages" or (
                mode in {"later-page", "html-502"} and len(asset_calls) > 1
            ):
                output += metadata_reply(
                    [{"name": "asset", "digest": "sha256:abc", "size": 1}]
                )
            else:
                code = 7 if mode == "statusless" else 1
                if mode == "statusless":
                    output = ""
                else:
                    status = (
                        404
                        if mode == "redaction"
                        else (502 if mode == "html-502" else 503)
                    )
                    output += f"HTTP/2.0 {status} Synthetic\nX-Secret: header-marker\nRetry-After: 12\n\n<html>body-marker</html>"
        program = (
            "import sys; sys.stdout.buffer.write("
            + repr(output.replace("\n", "\r\n").encode())
            + "); sys.stderr.write('stderr-marker'); sys.exit("
            + str(code)
            + ")"
        )
        return real_check_output([sys.executable, "-c", program], **kwargs)

    checks.github_assets.cache_clear()
    monkeypatch.setattr(checks, "urlopen", transport)
    monkeypatch.setattr(checks.subprocess, "check_output", child)
    monkeypatch.setattr(checks, "time", SimpleNamespace(sleep=sleeps.append))
    monkeypatch.setattr(checks, "snapshot", lambda _: {MIRROR_URL: MIRROR_PIN})
    try:
        failed = mode in {"redaction", "statusless"}
        assert checks.main(["--out", str(tmp_path / "urls.json")]) == int(failed)
        output = capfd.readouterr()
        for marker in ("header-marker", "body-marker", "stderr-marker"):
            assert marker not in output.out + output.err
        if mode == "statusless":
            assert "exit 7" in output.out
        assert sleeps == ([12] if mode in {"later-page", "html-502"} else [])
        assert len(asset_calls) == (2 if sleeps else 1)
        assert transport.call_count == 1
    finally:
        checks.github_assets.cache_clear()

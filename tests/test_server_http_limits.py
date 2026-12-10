"""#1173 review: bounded peers, offline binds and uncorrupted range responses."""

import contextlib
import errno
import http.client
import json
import os
import queue
import secrets
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.request
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import BinaryIO, cast
from urllib.parse import urlencode, urlsplit

import psutil
import pytest

from tests.home_isolation import state_directory_setting
from tests.server_fast_runtime import (
    install_fast_server_workers,
    run_cli_process,
    spawn_cli_process,
)
from tests.server_helpers import TOKEN, Client
from tests.server_helpers import client as client
from tests.server_helpers import work as work
from tests.test_server_remote_viewer import (
    HOST,
    remote_server,
    request,
    requires_safe_reads,
)
from wgsextract_cli.core.config import get_config_path
from wgsextract_cli.server import http_limits
from wgsextract_cli.server.http_api import Handler, Server
from wgsextract_cli.server.http_limits import LimitedHTTPServer
from wgsextract_cli.server.job_record import Job, save_record
from wgsextract_cli.server.jobs import JobManager
from wgsextract_cli.server.listener import exact_headers
from wgsextract_cli.server.operations import PathGuard


@pytest.fixture(autouse=True)
def _fast_runtime(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    install_fast_server_workers(monkeypatch)
    yield


def test_1173_review_unauthenticated_idle_peers_have_bounded_admission(
    tmp_path: Path,
) -> None:
    with remote_server(
        tmp_path, enabled=False, max_connections=1, header_timeout_seconds=0.15
    ) as server:
        with socket.create_connection(
            ("127.0.0.1", server.server_port), timeout=3
        ) as idle:
            with socket.create_connection(
                ("127.0.0.1", server.server_port), timeout=0.3
            ) as excess:
                assert excess.recv(1) == b""
            assert idle.recv(1) == b""
        deadline = time.monotonic() + 3
        while True:
            try:
                status, _, body = request(server, "/v1/health")
                if status == 200:
                    assert json.loads(body)["ok"]
                    break
            except (ConnectionError, http.client.RemoteDisconnected):
                pass
            assert time.monotonic() < deadline


def test_1173_review_header_deadline_expires_despite_dripped_bytes(
    tmp_path: Path,
) -> None:
    with remote_server(tmp_path, enabled=False, header_timeout_seconds=0.3) as server:
        with socket.create_connection(
            ("127.0.0.1", server.server_port), timeout=3
        ) as peer:
            peer.sendall(b"GET /v1/health HTTP/1.1\r\nX-Trace: ")
            stop = threading.Event()

            def drip() -> None:
                while not stop.wait(0.03):
                    try:
                        peer.sendall(b"x")
                    except OSError:
                        break

            sender = threading.Thread(target=drip)
            sender.start()
            try:
                try:
                    assert peer.recv(1) == b""
                except ConnectionResetError:
                    # Aborting an incomplete request can reset TCP when the
                    # peer is still sending. Both reset and EOF end the read.
                    pass
            finally:
                stop.set()
                sender.join(3)


@requires_safe_reads
def test_1173_review_header_deadline_does_not_interrupt_authenticated_stream(
    tmp_path: Path,
) -> None:
    file = tmp_path / "large"
    size = 33 * 1024 * 1024
    with file.open("wb") as output:
        output.truncate(size)
    with remote_server(tmp_path, header_timeout_seconds=0.1) as server:
        connection = http.client.HTTPConnection(
            "127.0.0.1", server.server_port, timeout=5
        )
        try:
            connection.request(
                "GET",
                "/v1/viewer-file?" + urlencode({"path": str(file)}),
                headers={
                    "Host": HOST,
                    "Authorization": f"Bearer {server.token}",
                    "Range": f"bytes=0-{size - 1}",
                },
            )
            response = connection.getresponse()
            assert response.status == 206
            time.sleep(0.25)
            data = response.read()
            assert len(data) == size and data.count(0) == size
        finally:
            connection.close()


def test_1173_review_numeric_bind_never_attempts_reverse_dns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def deny_dns(*args: object) -> str:
        raise AssertionError("numeric binding attempted reverse DNS")

    monkeypatch.setattr(socket, "getfqdn", deny_dns)
    with remote_server(tmp_path, enabled=False) as server:
        assert request(server, "/v1/health")[0] == 200


@pytest.mark.parametrize(
    ("token", "extra", "status"),
    [
        (None, "Content-Length: 2", 401),
        (TOKEN, "Content-Length: 1048577", 413),
        (TOKEN, "Content-Length: 2\r\nOrigin: https://example.invalid", 403),
        (TOKEN, "Content-Length: 2\r\nContent-Type: text/plain", 415),
        (TOKEN, "Content-Length: 2\r\nContent-Type: application/json", 100),
    ],
)
def test_1711_expect_continue_validates_before_first_response(
    client,
    token,
    extra,
    status,
) -> None:
    url = urlsplit(client.url)
    auth = f"Authorization: Bearer {token}\r\n" if token else ""
    with (
        socket.create_connection((url.hostname, url.port), timeout=5) as peer,
        peer.makefile("rb") as stream,
    ):
        peer.sendall(
            (
                "POST /v1/ops/info HTTP/1.1\r\n"
                f"Host: {url.netloc}\r\n{auth}Expect: 100-continue\r\n{extra}\r\n\r\n"
            ).encode()
        )
        # http.client skips provisional responses; inspect the first status.
        assert int(stream.readline().split()[1]) == status


@pytest.mark.parametrize(
    ("entry", "origins"),
    [
        ("lab.example?", False),
        ("https://lab.example#", True),
        ("lab.example:", False),
        ("https://@lab.example", True),
        ("HTTPS://lab.example", True),
    ],
)
def test_1711_allow_lists_require_exact_host_or_origin(entry, origins):
    with pytest.raises(ValueError, match="exact"):
        exact_headers(entry, origins=origins)


def test_2009_response_headers_cannot_contain_cr_or_lf() -> None:
    class HeaderFixture(Handler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(204)
            self.send_safe_header("X-Fixture\r\n", "line1\rline2\nline3")
            self.end_headers()

    with LimitedHTTPServer(
        ("127.0.0.1", 0),
        HeaderFixture,
        max_connections=1,
        header_timeout_seconds=5,
    ) as server:
        server.timeout = 5
        thread = threading.Thread(target=server.handle_request)
        thread.start()
        try:
            with contextlib.closing(
                http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            ) as connection:
                connection.request("GET", "/", headers={"Connection": "close"})
                response = connection.getresponse()
                assert response.status == 204
                assert response.getheader("X-Fixture") == "line1line2line3"
        finally:
            thread.join()


def test_1711_thread_start_failure_closes_accepted_peer(tmp_path, monkeypatch):
    original = threading.Thread.start

    def start(thread):
        if thread.name.endswith("(process_request_thread)"):
            raise RuntimeError("thread unavailable")
        original(thread)

    monkeypatch.setattr(threading.Thread, "start", start)
    with LimitedHTTPServer(
        ("127.0.0.1", 0),
        BaseHTTPRequestHandler,
        max_connections=1,
        header_timeout_seconds=5,
    ) as server:
        with socket.create_connection(server.server_address, timeout=5) as peer:
            accepted, address = server.get_request()
            with accepted:
                with pytest.raises(RuntimeError, match="thread unavailable"):
                    server.process_request(accepted, address)
                assert peer.recv(1) == b""


@requires_safe_reads
def test_1711_viewer_drops_stalled_writer(tmp_path, monkeypatch):
    monkeypatch.setattr(http_limits, "WRITE_TIMEOUT_SECONDS", 0.3)
    path = tmp_path / secrets.token_hex(12)
    with path.open("wb") as file:
        file.truncate(32 * 1024 * 1024)
    with remote_server(tmp_path, listen="127.0.0.1", max_connections=1) as server:
        peer = socket.socket()
        with peer:
            peer.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            peer.settimeout(5)
            peer.connect(("127.0.0.1", server.server_port))
            peer.sendall(
                (
                    f"GET /v1/viewer-file?{urlencode({'path': str(path)})} HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{server.server_port}\r\n"
                    f"Authorization: Bearer {server.token}\r\n\r\n"
                ).encode()
            )
            assert peer.recv(1, socket.MSG_PEEK) == b"H"
            # Don't consume the body; the writer must relinquish its only slot.
            deadline = time.monotonic() + 5
            while True:
                try:
                    if request(server, "/v1/health", origin=None)[0] == 200:
                        break
                except (ConnectionError, http.client.RemoteDisconnected):
                    pass
                assert time.monotonic() < deadline
                time.sleep(0.05)


def test_1173_review_loopback_rejects_public_advertisement(tmp_path: Path) -> None:
    manager = JobManager(tmp_path / "jobs", config_path=get_config_path())
    try:
        with pytest.raises(ValueError, match="non-loopback"):
            Server(
                0,
                "token",
                manager,
                PathGuard([tmp_path]),
                allowed_hosts=frozenset({HOST}),
                public_url=f"https://{HOST}",
            )
    finally:
        manager.shutdown()


@pytest.mark.skipif(
    sys.platform == "win32", reason="Windows always uses handle-relative opens"
)
def test_1173_review_unsafe_platform_fails_closed_before_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    file = tmp_path / "private"
    file.write_bytes(b"private bytes")
    monkeypatch.setattr(os, "supports_dir_fd", set())
    with remote_server(tmp_path) as server:
        status, _, body = request(
            server, "/v1/viewer-file?" + urlencode({"path": str(file)})
        )
        assert status == 503
        assert json.loads(body)["error"]["code"] == "viewer_unavailable"
        assert b"private bytes" not in body


@requires_safe_reads
def test_1173_review_directory_and_fdopen_failures_do_not_leak_descriptors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    file = tmp_path / "regular"
    file.write_bytes(b"reads")
    # A subdirectory, not the root: the walk opens its ancestors before refusing.
    directory = tmp_path / "directory"
    directory.mkdir()
    process = psutil.Process()
    open_handles = process.num_handles if sys.platform == "win32" else process.num_fds
    with remote_server(tmp_path) as server:
        request(server, "/v1/health")
        baseline = open_handles()
        for _ in range(8):
            assert (
                request(
                    server, "/v1/viewer-file?" + urlencode({"path": str(directory)})
                )[0]
                == 403
            )
        assert open_handles() <= baseline + 2

        def fdopen_failure(*args: object, **kwargs: object) -> None:
            raise OSError(errno.EIO, "cannot wrap descriptor")

        monkeypatch.setattr(os, "fdopen", fdopen_failure)
        for _ in range(8):
            assert (
                request(server, "/v1/viewer-file?" + urlencode({"path": str(file)}))[0]
                == 403
            )
        assert open_handles() <= baseline + 2


@requires_safe_reads
@pytest.mark.parametrize(
    "changed",
    [
        pytest.param(False, id="read-error"),
        pytest.param(
            True,
            marks=pytest.mark.skipif(
                sys.platform == "win32", reason="Windows denies write sharing"
            ),
            id="file-change-1711",
        ),
    ],
)
def test_1173_and_1711_stream_failure_aborts_without_appending_http_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: bool
) -> None:
    file = tmp_path / secrets.token_hex(12)
    file.write_bytes(b"0123456789")
    original = file.stat()
    fdopen = os.fdopen

    class BrokenRead:
        def __init__(self, descriptor: int, mode: str) -> None:
            self.file = cast(BinaryIO, fdopen(descriptor, mode))
            self.read_once = False

        def fileno(self) -> int:
            return self.file.fileno()

        def seek(self, offset: int) -> int:
            return self.file.seek(offset)

        def read(self, size: int) -> bytes:
            if self.read_once:
                if not changed:
                    raise OSError(errno.EIO, "read failure")
                with file.open("r+b") as output:
                    output.seek(4)
                    output.write(b"abcdef")
                os.utime(
                    file,
                    ns=(original.st_atime_ns, original.st_mtime_ns + 2_000_000_000),
                )
                return self.file.read(size)
            self.read_once = True
            return self.file.read(min(size, 4))

        def close(self) -> None:
            self.file.close()

        def __enter__(self) -> "BrokenRead":
            return self

        def __exit__(self, *exc: object) -> None:
            self.close()

    monkeypatch.setattr(os, "fdopen", BrokenRead)
    with remote_server(tmp_path, listen="127.0.0.1") as server:
        with pytest.raises(http.client.IncompleteRead) as failure:
            request(
                server, "/v1/viewer-file?" + urlencode({"path": str(file)}), origin=None
            )
        assert failure.value.partial == b"0123"


def test_1173_review_config_lists_saved_and_default_server_settings(
    tmp_path: Path,
) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        state_directory_setting(tmp_path)
        + '[server]\nlisten="0.0.0.0:8080"\npublic_url="https://genomes.example"\n'
        + 'allowed_hosts=["genomes.example"]\nviewer_files=true\n',
        encoding="utf-8",
    )
    result = run_cli_process(["--config", str(config), "config"], timeout=30)
    assert result.returncode == 0, result.stderr
    rows = {
        line.split()[0]: line.split()
        for line in result.stdout.splitlines()
        if line.startswith("server.")
    }
    assert rows["server.listen"][1:] == ["0.0.0.0:8080", "[SET]"]
    assert rows["server.public_url"][1:] == ["https://genomes.example", "[SET]"]
    assert rows["server.viewer_files"][-1] == "[SET]"
    assert rows["server.max_connections"][-1] == "[DEFAULT/UNSET]"


def test_1173_review_explicit_cli_port_overrides_saved_listen_port(
    tmp_path: Path,
) -> None:
    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))
        saved_port = held.getsockname()[1]
        config = tmp_path / "config.toml"
        config.write_text(
            state_directory_setting(tmp_path)
            + f'[server]\nlisten="127.0.0.1:{saved_port}"\n'
            + 'public_url="https://genomes.example"\nallowed_hosts=["genomes.example"]\n',
            encoding="utf-8",
        )
        with (tmp_path / "server.log").open("w", encoding="utf-8") as log:
            process = spawn_cli_process(
                [
                    "--config",
                    str(config),
                    "serve",
                    "--listen",
                    "127.0.0.1",
                    "--port",
                    "0",
                    "--ready-json",
                ],
                stdout=subprocess.PIPE,
                stderr=log,
                text=True,
                encoding="utf-8",
            )
            assert process.stdout is not None
            stdout = process.stdout
            lines: queue.Queue[str] = queue.Queue()
            reader = threading.Thread(
                target=lambda: lines.put(stdout.readline()), daemon=True
            )
            reader.start()
            try:
                address = json.loads(lines.get(timeout=30))
                port = urlsplit(address["url"]).port
                assert port is not None and port != saved_port
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    connection.request("GET", "/v1/health")
                    response = connection.getresponse()
                    assert response.status == 200
                    assert json.loads(response.read())["ok"]
                finally:
                    connection.close()
            finally:
                process.terminate()
                process.wait(timeout=30)
                reader.join(3)


def test_1173_review_advertised_url_connects_through_allowlisted_proxy(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "jobs"
    directory.mkdir()
    job = Job(
        id="local-context",
        op="reads/sort",
        kind="job",
        params={},
        status="succeeded",
        origin={"surface": "person", "people": ["Example Person"]},
    )
    save_record(directory, job.record())
    (directory / f"{job.id}.log").write_text(
        "Origin: From Example Person's page\n", encoding="utf-8"
    )
    manager = JobManager(directory, config_path=get_config_path())

    class Proxy(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_GET(self) -> None:  # noqa: N802
            connection = http.client.HTTPConnection(
                "127.0.0.1", backend.server_port, timeout=5
            )
            try:
                connection.request("GET", self.path, headers=dict(self.headers))
                result = connection.getresponse()
                data = result.read()
                self.send_response(result.status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            finally:
                connection.close()

    proxy = LimitedHTTPServer(
        ("127.0.0.1", 0),
        Proxy,
        max_connections=2,
        header_timeout_seconds=10,
    )
    authority = f"127.0.0.1:{proxy.server_port}"
    backend = Server(
        0,
        "private-test-token",
        manager,
        PathGuard([tmp_path]),
        listen="0.0.0.0",
        allowed_hosts=frozenset({authority}),
        public_url=f"http://{authority}",
    )
    threads = [
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        for server in (proxy, backend)
    ]
    for thread in threads:
        thread.start()
    try:
        assert "0.0.0.0" in backend.bind_url and "0.0.0.0" not in backend.url
        destination = urlsplit(backend.url)
        assert destination.hostname is not None
        connection = http.client.HTTPConnection(
            destination.hostname, destination.port, timeout=5
        )
        try:
            connection.request(
                "GET",
                "/v1/health",
                headers={"Authorization": f"Bearer {backend.token}"},
            )
            response = connection.getresponse()
            assert response.status == 200
            assert json.loads(response.read())["ok"]
            connection.request(
                "GET",
                f"/v1/jobs/{job.id}/log",
                headers={"Authorization": f"Bearer {backend.token}"},
            )
            response = connection.getresponse()
            assert response.status == 403
            assert "Example Person" not in response.read().decode()
        finally:
            connection.close()
        assert (
            request(backend, "/v1/health", host=f"0.0.0.0:{backend.server_port}")[0]
            == 403
        )
    finally:
        for server in (proxy, backend):
            server.shutdown()
            server.server_close()
        for thread in threads:
            thread.join(3)
        manager.shutdown()


def test_requests_need_the_token_and_a_local_host(client):
    assert client.request("GET", "/health", token=None)[0] == 200
    for token in (None, "wrong"):
        status, body = client.request("GET", "/ops", token=token)
        assert (status, body["error"]["code"]) == (401, "unauthorized")
    status, body = client.request("GET", "/ops", headers={"Host": "evil.example"})
    assert (status, body["error"]["code"]) == (403, "bad_host")
    status, body = client.request(
        "GET", "/ops", headers={"Origin": "https://evil.example"}
    )
    assert (status, body["error"]["code"]) == (403, "bad_origin")


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ([("Content-Length", "-1")], 400),
        ([], 411),
        ([("Transfer-Encoding", "chunked")], 400),
        ([("Content-Length", "0"), ("Content-Length", "0")], 400),
        ([("Content-Length", "\xa00")], 400),
    ],
)
def test_bad_lengths_are_refused_and_errors_close_the_connection(
    client, headers, status
):
    # #1209: invalid or missing framing must be rejected before reading a body.
    host, port = client.url.removeprefix("http://").removesuffix("/v1").split(":")
    connection = http.client.HTTPConnection(host, int(port), timeout=30)
    connection.putrequest("POST", "/v1/ops/info")
    connection.putheader("Authorization", "Bearer " + TOKEN)
    connection.putheader("Content-Type", "application/json")
    for name, value in headers:
        connection.putheader(name, value)
    connection.endheaders()
    response = connection.getresponse()
    assert response.status == status
    assert json.loads(response.read())["error"]["code"] == "bad_length"
    assert response.headers["Connection"] == "close"
    connection.close()


@pytest.mark.parametrize(
    ("length", "expected"),
    [(1, (409, "job_id_in_use")), (2, (400, "bad_length")), (2, None)],
    ids=["complete-malformed-json", "truncated-body", "stalled-body"],
)
def test_1297_duplicate_job_reply_checks_body_framing(
    client, work, length, expected, monkeypatch
):
    if expected is None:
        from wgsextract_cli.server import http_api, http_request

        real_read_body = http_request.read_request_body

        def short_timeout_read(
            handler, *, max_bytes=http_request.MAX_BODY_BYTES, timeout=0.3
        ):
            return real_read_body(handler, max_bytes=max_bytes, timeout=timeout)

        monkeypatch.setattr(http_request, "read_request_body", short_timeout_read)
        monkeypatch.setattr(http_api, "read_request_body", short_timeout_read)
    job_id = "86f82f25-86e5-423f-acec-1c996d97e259"
    path = "/ops/example-genome/list"
    status, job = client.request(
        "POST",
        path + "?wait=30",
        {"target_root": str(work)},
        headers={"X-WGSE-Job-ID": job_id},
    )
    assert (status, job["id"], job["status"]) == (200, job_id, "succeeded")

    # Headers and body can arrive separately. Closing with unread bytes can
    # abort the connection before the client sees the 409 on Windows.
    host, port = client.url.removeprefix("http://").removesuffix("/v1").split(":")
    connection = http.client.HTTPConnection(host, int(port), timeout=30)
    try:
        connection.putrequest("POST", "/v1" + path)
        connection.putheader("Authorization", "Bearer " + TOKEN)
        connection.putheader("X-WGSE-Job-ID", job_id)
        connection.putheader("Content-Type", "application/json")
        connection.putheader("Content-Length", str(length))
        connection.endheaders()
        connection.send(b"{")
        if expected is None:
            # Leave the write side open so only the input deadline ends the read.
            with pytest.raises(
                (
                    http.client.RemoteDisconnected,
                    ConnectionAbortedError,
                    ConnectionResetError,
                )
            ):
                connection.getresponse()
            return
        if length == 2:
            assert connection.sock is not None
            connection.sock.shutdown(socket.SHUT_WR)
        with connection.getresponse() as response:
            assert (
                response.status,
                json.loads(response.read())["error"]["code"],
            ) == expected
    finally:
        connection.close()


def test_1209_job_log_tails_text_and_disallows_caching(client, tmp_path, work):
    status, job = client.request(
        "POST", "/ops/example-genome/list?wait=10", {"target_root": str(work)}
    )
    assert status == 200
    job_id = job["id"]
    content = b"old\r\n" * 20_000 + b"boundary\r\n" + b"x" * 65_530 + b"\r\nend"
    (tmp_path / "state" / "jobs" / f"{job_id}.log").write_bytes(content)
    path = f"/jobs/{job_id}/log"

    assert client.request("GET", f"{path}?tail=-1")[0] == 400
    assert client.request("GET", f"{path}?max_bytes=-1")[0] == 400
    request = urllib.request.Request(
        client.url + path + "?tail=2", headers={"Authorization": f"Bearer {TOKEN}"}
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        assert response.headers["Cache-Control"] == "no-store"
        assert response.headers["X-WGSE-Log-Truncated"] == "1"
        assert response.read() == b"x" * 65_530 + b"\nend\n"
    assert client.request("GET", f"{path}?tail=2&max_bytes=8") == (
        200,
        "xxx\nend\n",
    )
    assert client.request("GET", f"{path}?tail=0") == (
        200,
        content.decode().replace("\r\n", "\n") + "\n",
    )


def test_2009_raw_job_log_supports_resume_and_refuses_an_external_log(
    client: Client, tmp_path: Path, work: Path
) -> None:
    status, job = client.request(
        "POST", "/ops/example-genome/list?wait=10", {"target_root": str(work)}
    )
    assert status == 200
    job_id = job["id"]
    log = tmp_path / "state" / "jobs" / f"{job_id}.log"
    log.write_bytes(b"first\r\nsecond")
    path = f"/jobs/{job_id}/log"
    url = client.url + path + "?raw=1"
    headers = {"Authorization": f"Bearer {TOKEN}", "Range": "bytes=4-8"}
    with urllib.request.urlopen(
        urllib.request.Request(url, headers=headers), timeout=10
    ) as response:
        assert response.status == 206
        assert response.headers["Content-Range"] == "bytes 4-8/13"
        assert response.read() == b"t\r\nse"
    with urllib.request.urlopen(
        urllib.request.Request(url, headers=headers, method="HEAD"), timeout=10
    ) as response:
        assert response.headers["Content-Length"] == "5"
        assert response.read() == b""
    assert client.request("GET", f"{path}?raw=1&tail=2")[0] == 400
    assert client.request("GET", f"{path}?raw=1", token=None)[0] == 401
    outside = tmp_path / "outside.log"
    outside.write_text("private", encoding="utf-8")
    log.unlink()
    try:
        log.symlink_to(outside)
    except OSError:
        log.mkdir()
    assert client.request("GET", f"{path}?raw=1")[0] == 403
    assert client.request("GET", path)[0] == 403


@pytest.mark.skipif(sys.platform != "win32", reason="native Windows file sharing")
def test_2009_windows_can_read_and_download_a_log_while_a_writer_holds_it(
    client: Client, tmp_path: Path, work: Path
) -> None:
    status, job = client.request(
        "POST", "/ops/example-genome/list?wait=10", {"target_root": str(work)}
    )
    assert status == 200
    job_id = job["id"]
    log = tmp_path / "state" / "jobs" / f"{job_id}.log"
    path = f"/jobs/{job_id}/log"
    with log.open("wb") as writer:
        writer.write(b"live log\r\n")
        writer.flush()
        assert client.request("GET", path) == (200, "live log\n")
        request = urllib.request.Request(
            client.url + path + "?raw=1", headers={"Authorization": f"Bearer {TOKEN}"}
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            assert response.read() == b"live log\r\n"
        writer.write(b"more\r\n")
        writer.flush()
        assert client.request("GET", path) == (200, "live log\nmore\n")


def test_a_client_resetting_its_connection_prints_no_traceback(client, capfd):
    # Issue #554: on Windows, PowerShell's Invoke-RestMethod resets its idle
    # keep-alive connection, and `wgsextract serve` printed a ConnectionResetError
    # traceback on stderr for each one.
    host, port = client.url.removeprefix("http://").removesuffix("/v1").split(":")
    before = set(threading.enumerate())

    def handlers() -> set[threading.Thread]:
        return {t for t in set(threading.enumerate()) - before if t.is_alive()}

    with socket.create_connection((host, int(port)), timeout=30) as sock:
        # An unfinished request line: its handler waits to read the rest.
        sock.sendall(b"GET /v1/health HTTP/1.1")
        deadline = time.monotonic() + 30
        while not handlers() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert handlers(), "the server never picked up the connection"
        # Linger 0: closing sends a reset, as Windows does.
        linger = struct.pack("HH" if sys.platform == "win32" else "ii", 1, 0)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
    deadline = time.monotonic() + 30
    while handlers() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not handlers(), "the reset connection's handler never finished"
    stderr = capfd.readouterr().err
    assert client.request("GET", "/health", token=None)[0] == 200
    assert "Traceback" not in stderr


def test_2336_early_refused_posts_with_unread_bodies_return_403_reliably(
    client: Client,
) -> None:
    payload = {"input": "/tmp/sample.bam", "padding": "x" * 256}
    for _ in range(32):
        status, reply = client.request(
            "POST",
            "/ops/info",
            payload,
            headers={"Origin": "https://evil.example"},
        )
        assert (status, reply["error"]["code"]) == (403, "bad_origin")

    # Draining the unread body must keep the connection closed and never parse
    # drained bytes (even a valid HTTP request) as a follow-up request.
    host, port = client.url.removeprefix("http://").removesuffix("/v1").split(":")
    smuggled = (
        f"GET /v1/health HTTP/1.1\r\nHost: {host}:{port}\r\nConnection: close\r\n\r\n"
    ).encode()
    raw_request = (
        f"POST /v1/ops/info HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        f"Authorization: Bearer {TOKEN}\r\n"
        f"Origin: https://evil.example\r\n"
        f"Content-Type: application/json\r\n"
        f"Content-Length: {len(smuggled)}\r\n"
        f"\r\n"
    ).encode() + smuggled
    with socket.create_connection((host, int(port)), timeout=5) as peer:
        peer.sendall(raw_request)
        chunks: list[bytes] = []
        while chunk := peer.recv(4096):
            chunks.append(chunk)
    response = b"".join(chunks)
    assert response.startswith(b"HTTP/1.1 403 ")
    assert response.count(b"HTTP/1.1 ") == 1
    assert b'"code":"bad_origin"' in response


def test_2336_error_drain_skips_chunked_oversized_and_consumed_bodies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.server import http_request

    def _wait_health(server: Server) -> None:
        deadline = time.monotonic() + 2.0
        while True:
            try:
                if request(server, "/v1/health", origin=None)[0] == 200:
                    return
            except (ConnectionError, http.client.RemoteDisconnected):
                pass
            assert time.monotonic() < deadline
            time.sleep(0.02)

    def _send_and_read_status(
        server: Server, raw: bytes
    ) -> tuple[socket.socket, bytes]:
        # With max_connections=1, the previous health check's thread can still
        # be releasing its semaphore slot for a few microseconds after EOF.
        deadline = time.monotonic() + 2.0
        while True:
            peer = socket.create_connection(
                ("127.0.0.1", server.server_port), timeout=5
            )
            try:
                peer.sendall(raw)
                with peer.makefile("rb") as stream:
                    first_line = stream.readline()
                if first_line:
                    return peer, first_line
            except OSError:
                pass
            peer.close()
            assert time.monotonic() < deadline
            time.sleep(0.01)

    with remote_server(
        tmp_path, enabled=False, listen="127.0.0.1", max_connections=1
    ) as server:
        host = f"127.0.0.1:{server.server_port}"
        auth = f"Authorization: Bearer {server.token}\r\n"

        # With a long drain timeout, cases that must not drain release the lone
        # connection slot immediately even while the client stays connected.
        monkeypatch.setattr(http_request, "ERROR_DRAIN_TIMEOUT_SECONDS", 5.0)
        for raw, expected_status in (
            (
                (
                    f"POST /v1/ops/info HTTP/1.1\r\nHost: {host}\r\n{auth}"
                    "Origin: https://evil.example\r\n"
                    "Transfer-Encoding: chunked\r\n\r\n"
                ).encode(),
                b"HTTP/1.1 403 ",
            ),
            (
                (
                    f"POST /v1/ops/info HTTP/1.1\r\nHost: {host}\r\n{auth}"
                    "Origin: https://evil.example\r\n"
                    f"Content-Length: {http_request.ERROR_DRAIN_MAX_BYTES + 1}\r\n\r\n"
                ).encode(),
                b"HTTP/1.1 403 ",
            ),
            (
                (
                    f"POST /v1/estimate HTTP/1.1\r\nHost: {host}\r\n{auth}"
                    "Content-Type: application/json\r\n"
                    "Content-Length: 1\r\n\r\n{"
                ).encode(),
                b"HTTP/1.1 400 ",
            ),
        ):
            started = time.monotonic()
            peer, first_line = _send_and_read_status(server, raw)
            with peer:
                assert first_line.startswith(expected_status), first_line
                _wait_health(server)
                assert time.monotonic() - started < 2.0

        # A stalled small unread body stops draining after the short timeout.
        monkeypatch.setattr(http_request, "ERROR_DRAIN_TIMEOUT_SECONDS", 0.15)
        stalled, first_line = _send_and_read_status(
            server,
            (
                f"POST /v1/ops/info HTTP/1.1\r\nHost: {host}\r\n{auth}"
                "Origin: https://evil.example\r\n"
                "Content-Length: 16\r\n\r\n"
            ).encode(),
        )
        with stalled:
            assert first_line.startswith(b"HTTP/1.1 403 "), first_line
            _wait_health(server)

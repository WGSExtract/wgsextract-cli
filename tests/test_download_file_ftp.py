"""Offline passive FTP download tests against a loopback FTP server (#2733)."""

from __future__ import annotations

import hashlib
import socket
import socketserver
import threading
import time
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path

import pytest

from wgsextract_cli.core import download_progress, execution_context, operation_signals
from wgsextract_cli.core.errors import NetworkRestricted
from wgsextract_cli.core.ref_library import downloads
from wgsextract_cli.core.ref_library.catalog import PINNED_GENOME_SIZES

PR1_URL = "ftp://ftp.ccb.jhu.edu/pub/data/Homo_sapiens/PR1/v3.0/Assembly/PR1.fa.gz"
PR1_SIZE = 894_597_914


class LoopbackFtpServer:
    """Minimal passive-mode binary FTP server bound to 127.0.0.1."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = dict(files)
        self.support_rest = True
        self.support_size = True
        self.truncate_to: int | None = None
        self.completion_reply = "226 Transfer complete"
        self.temp_failures = 0
        self.chunk_size = 64 * 1024
        self.pause_after_first_chunk: threading.Event | None = None
        self.first_chunk_sent = threading.Event()
        self._lock = threading.Lock()
        self.commands: list[tuple[str, str]] = []
        self.connections = 0
        self._active_sockets: set[socket.socket] = set()

        owner = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                with owner._lock:
                    owner.connections += 1
                    owner._active_sockets.add(self.connection)
                pasv_sock: socket.socket | None = None
                rest_offset = 0
                try:
                    self._send("220 Loopback FTP ready")
                    for raw_line in self.rfile:
                        line = raw_line.decode("ascii", errors="replace").strip()
                        if not line:
                            continue
                        cmd, _, arg = line.partition(" ")
                        cmd_upper = cmd.upper()
                        with owner._lock:
                            owner.commands.append((cmd_upper, arg))

                        if cmd_upper == "USER":
                            self._send("331 Password required")
                        elif cmd_upper == "PASS":
                            self._send("230 Logged in")
                        elif cmd_upper == "TYPE":
                            self._send("200 Type set to I")
                        elif cmd_upper == "SIZE":
                            if not owner.support_size:
                                self._send("502 SIZE not implemented")
                            elif arg in owner.files:
                                self._send(f"213 {len(owner.files[arg])}")
                            else:
                                self._send("550 File not found")
                        elif cmd_upper == "PASV":
                            if pasv_sock is not None:
                                owner._close_socket(pasv_sock)
                            pasv_sock = socket.socket(
                                socket.AF_INET, socket.SOCK_STREAM
                            )
                            pasv_sock.bind(("127.0.0.1", 0))
                            pasv_sock.listen(1)
                            pasv_sock.settimeout(5.0)
                            with owner._lock:
                                owner._active_sockets.add(pasv_sock)
                            port = pasv_sock.getsockname()[1]
                            p1, p2 = divmod(port, 256)
                            self._send(
                                f"227 Entering Passive Mode (127,0,0,1,{p1},{p2})"
                            )
                        elif cmd_upper == "EPSV":
                            if pasv_sock is not None:
                                owner._close_socket(pasv_sock)
                            pasv_sock = socket.socket(
                                socket.AF_INET, socket.SOCK_STREAM
                            )
                            pasv_sock.bind(("127.0.0.1", 0))
                            pasv_sock.listen(1)
                            pasv_sock.settimeout(5.0)
                            with owner._lock:
                                owner._active_sockets.add(pasv_sock)
                            port = pasv_sock.getsockname()[1]
                            self._send(
                                f"229 Entering Extended Passive Mode (|||{port}|)"
                            )
                        elif cmd_upper == "REST":
                            if not owner.support_rest:
                                rest_offset = 0
                                self._send("502 REST not implemented")
                            else:
                                rest_offset = int(arg)
                                self._send(f"350 Restarting at {rest_offset}")
                        elif cmd_upper == "RETR":
                            if owner.temp_failures > 0:
                                owner.temp_failures -= 1
                                rest_offset = 0
                                if pasv_sock is not None:
                                    owner._close_socket(pasv_sock)
                                    pasv_sock = None
                                self._send("421 Service temporarily unavailable")
                                continue
                            if arg not in owner.files:
                                rest_offset = 0
                                if pasv_sock is not None:
                                    owner._close_socket(pasv_sock)
                                    pasv_sock = None
                                self._send("550 File not found")
                                continue
                            if pasv_sock is None:
                                self._send("425 Use PASV first")
                                continue
                            payload = owner.files[arg][rest_offset:]
                            rest_offset = 0
                            if owner.truncate_to is not None:
                                payload = payload[: owner.truncate_to]
                            self._send(
                                f"150 Opening BINARY mode data connection ({len(payload)} bytes)"
                            )
                            data_conn: socket.socket | None = None
                            try:
                                data_conn, _ = pasv_sock.accept()
                                with owner._lock:
                                    owner._active_sockets.add(data_conn)
                                sent_first = False
                                for offset in range(0, len(payload), owner.chunk_size):
                                    chunk = payload[offset : offset + owner.chunk_size]
                                    data_conn.sendall(chunk)
                                    if not sent_first:
                                        sent_first = True
                                        owner.first_chunk_sent.set()
                                        if owner.pause_after_first_chunk is not None:
                                            owner.pause_after_first_chunk.wait(
                                                timeout=5.0
                                            )
                            except OSError:
                                return
                            finally:
                                if data_conn is not None:
                                    owner._close_socket(data_conn)
                                owner._close_socket(pasv_sock)
                                pasv_sock = None
                            self._send(owner.completion_reply)
                        elif cmd_upper == "QUIT":
                            self._send("221 Goodbye")
                            return
                        else:
                            self._send("502 Command not implemented")
                except OSError:
                    return
                finally:
                    if pasv_sock is not None:
                        owner._close_socket(pasv_sock)
                    owner._close_socket(self.connection)

            def _send(self, message: str) -> None:
                self.wfile.write(f"{message}\r\n".encode("ascii"))
                self.wfile.flush()

        class ReusableTCPServer(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._server = ReusableTCPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(
            target=self._server.serve_forever, args=(0.01,), daemon=True
        )
        self._thread.start()

    def _close_socket(self, sock: socket.socket) -> None:
        with self._lock:
            self._active_sockets.discard(sock)
        with suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)
        with suppress(OSError):
            sock.close()

    def url_for(self, path: str) -> str:
        if not path.startswith("/"):
            path = "/" + path
        return f"ftp://127.0.0.1:{self.port}{path}"

    def close(self) -> None:
        if self.pause_after_first_chunk is not None:
            self.pause_after_first_chunk.set()
        with self._lock:
            sockets = list(self._active_sockets)
            self._active_sockets.clear()
        for sock in sockets:
            with suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            with suppress(OSError):
                sock.close()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


@pytest.fixture
def ftp_server(monkeypatch: pytest.MonkeyPatch) -> Iterator[LoopbackFtpServer]:
    payload = bytes(i % 251 for i in range(512 * 1024))
    server = LoopbackFtpServer({"/pub/PR1.fa.gz": payload})
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    try:
        yield server
    finally:
        server.close()


def test_ftp_full_passive_binary_download_reports_live_speed(
    ftp_server: LoopbackFtpServer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = ftp_server.files["/pub/PR1.fa.gz"]
    dest = tmp_path / "PR1.fa.gz"
    ftp_server.chunk_size = 64 * 1024

    # Deterministic monotonic clock (no sleeps) so TransferRateTracker emits live speed.
    clock_value = 100.0

    def fake_monotonic() -> float:
        nonlocal clock_value
        clock_value += 0.2
        return clock_value

    monkeypatch.setattr(download_progress, "STALL_CHECK_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(time, "monotonic", fake_monotonic)

    callbacks: list[tuple[int, int, float]] = []
    events: list[operation_signals.ProgressEvent] = []

    with execution_context.bound(progress=events.append):
        ok = downloads.download_file(
            ftp_server.url_for("/pub/PR1.fa.gz"),
            str(dest),
            progress_callback=lambda done, total, speed: callbacks.append(
                (done, total, speed)
            ),
            use_cache=False,
        )

    assert ok
    assert dest.read_bytes() == payload
    assert not (tmp_path / "PR1.fa.gz.partial").exists()
    assert ("TYPE", "I") in ftp_server.commands
    assert any(cmd in {"PASV", "EPSV"} for cmd, _ in ftp_server.commands)
    assert ("SIZE", "/pub/PR1.fa.gz") in ftp_server.commands
    assert ("RETR", "/pub/PR1.fa.gz") in ftp_server.commands
    assert callbacks
    assert callbacks[-1][:2] == (len(payload), len(payload))
    assert any(speed > 0 for _, _, speed in callbacks)
    assert any(
        event.bytes_per_second is not None and event.bytes_per_second > 0
        for event in events
    )
    assert events[-1].bytes_done == len(payload)
    assert events[-1].bytes_total == len(payload)


def test_ftp_resumes_from_partial_via_rest(
    ftp_server: LoopbackFtpServer, tmp_path: Path
) -> None:
    payload = ftp_server.files["/pub/PR1.fa.gz"]
    url = ftp_server.url_for("/pub/PR1.fa.gz")
    dest = tmp_path / "PR1.fa.gz"
    partial = tmp_path / "PR1.fa.gz.partial"

    # First run cancels after receiving the first chunk, leaving a valid .partial.
    cancel = threading.Event()
    ftp_server.chunk_size = 64 * 1024
    assert not downloads.download_file(
        url,
        str(dest),
        progress_callback=lambda done, total, speed: cancel.set(),
        cancel_event=cancel,
        use_cache=False,
    )
    assert not dest.exists()
    kept = partial.read_bytes()
    assert 0 < len(kept) < len(payload)
    assert payload.startswith(kept)

    # Second run resumes from the exact offset via REST <offset>.
    ftp_server.commands.clear()
    assert downloads.download_file(url, str(dest), use_cache=False)

    assert dest.read_bytes() == payload
    assert not partial.exists()
    assert ("REST", str(len(kept))) in ftp_server.commands
    assert ("RETR", "/pub/PR1.fa.gz") in ftp_server.commands


def test_ftp_falls_back_to_byte_zero_when_rest_is_refused(
    ftp_server: LoopbackFtpServer, tmp_path: Path
) -> None:
    payload = ftp_server.files["/pub/PR1.fa.gz"]
    url = ftp_server.url_for("/pub/PR1.fa.gz")
    dest = tmp_path / "PR1.fa.gz"
    partial = tmp_path / "PR1.fa.gz.partial"

    cancel = threading.Event()
    ftp_server.chunk_size = 64 * 1024
    assert not downloads.download_file(
        url,
        str(dest),
        progress_callback=lambda done, total, speed: cancel.set(),
        cancel_event=cancel,
        use_cache=False,
    )
    kept_len = len(partial.read_bytes())
    assert 0 < kept_len < len(payload)

    ftp_server.support_rest = False
    ftp_server.commands.clear()
    assert downloads.download_file(url, str(dest), use_cache=False)

    assert dest.read_bytes() == payload
    assert not partial.exists()
    assert ("REST", str(kept_len)) in ftp_server.commands
    assert ("RETR", "/pub/PR1.fa.gz") in ftp_server.commands


def test_ftp_cancellation_mid_transfer_aborts_promptly_without_publishing(
    ftp_server: LoopbackFtpServer, tmp_path: Path
) -> None:
    dest = tmp_path / "PR1.fa.gz"
    ftp_server.chunk_size = 32 * 1024
    release_server = threading.Event()
    ftp_server.pause_after_first_chunk = release_server
    token = operation_signals.CancelToken()

    outcome: list[bool] = []

    def run() -> None:
        outcome.append(
            downloads.download_file(
                ftp_server.url_for("/pub/PR1.fa.gz"),
                str(dest),
                cancel_event=token,
                use_cache=False,
            )
        )

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    try:
        assert ftp_server.first_chunk_sent.wait(timeout=5.0)
        token.cancel()
        worker.join(timeout=3.0)
        assert not worker.is_alive()
    finally:
        release_server.set()
        worker.join(timeout=2.0)

    assert outcome == [False]
    assert not dest.exists()


def test_ftp_truncated_transfer_fails_closed_without_publishing(
    ftp_server: LoopbackFtpServer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dest = tmp_path / "PR1.fa.gz"
    monkeypatch.setattr(downloads, "DOWNLOAD_ATTEMPTS", 2)
    ftp_server.truncate_to = 1024  # SIZE is 512 KiB; server cuts off early.

    assert not downloads.download_file(
        ftp_server.url_for("/pub/PR1.fa.gz"),
        str(dest),
        use_cache=False,
    )
    assert not dest.exists()


def test_ftp_non_226_completion_fails_closed_without_publishing(
    ftp_server: LoopbackFtpServer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dest = tmp_path / "PR1.fa.gz"
    monkeypatch.setattr(downloads, "DOWNLOAD_ATTEMPTS", 1)
    ftp_server.completion_reply = "426 Connection closed; transfer aborted"

    assert not downloads.download_file(
        ftp_server.url_for("/pub/PR1.fa.gz"),
        str(dest),
        use_cache=False,
    )
    assert not dest.exists()


def test_ftp_retries_transient_4xx_error_and_succeeds(
    ftp_server: LoopbackFtpServer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = ftp_server.files["/pub/PR1.fa.gz"]
    dest = tmp_path / "PR1.fa.gz"
    monkeypatch.setattr(downloads, "DOWNLOAD_ATTEMPTS", 3)
    ftp_server.temp_failures = 2

    assert downloads.download_file(
        ftp_server.url_for("/pub/PR1.fa.gz"),
        str(dest),
        expected_sha256=hashlib.sha256(payload).hexdigest(),
        use_cache=False,
    )
    assert dest.read_bytes() == payload


@pytest.mark.parametrize(
    "bad_url",
    [
        "ftp://127.0.0.1:{port}/pub/PR1.fa.gz%0d%0aQUIT",
        "ftp://127.0.0.1:{port}/pub/PR1.fa.gz\r\nQUIT",
        "ftp://127.0.0.1:{port}/pub/PR1%0a.fa.gz",
        "ftp://user%0d%0a:pass@127.0.0.1:{port}/pub/PR1.fa.gz",
        "ftp://user:pass%0d%0a@127.0.0.1:{port}/pub/PR1.fa.gz",
        "ftp:///pub/PR1.fa.gz",
        "ftp://127.0.0.1:{port}/",
        "ftp://127.0.0.1:{port}",
    ],
)
def test_ftp_rejects_malformed_and_crlf_injection_urls_before_connecting(
    ftp_server: LoopbackFtpServer,
    tmp_path: Path,
    bad_url: str,
) -> None:
    dest = tmp_path / "PR1.fa.gz"
    url = bad_url.format(port=ftp_server.port)

    with pytest.raises(ValueError, match="Invalid FTP download URL"):
        downloads.download_file(url, str(dest), use_cache=False)

    assert ftp_server.connections == 0
    assert not dest.exists()


def test_ftp_enforces_public_download_origins(
    ftp_server: LoopbackFtpServer, tmp_path: Path
) -> None:
    dest = tmp_path / "PR1.fa.gz"
    url = ftp_server.url_for("/pub/PR1.fa.gz")

    with execution_context.bound(
        public_http_origins=frozenset({"ftp://other.example"})
    ):
        with pytest.raises(NetworkRestricted, match="outside the approved public"):
            downloads.download_file(url, str(dest), use_cache=False)

    assert ftp_server.connections == 0
    assert not dest.exists()

    approved = f"ftp://127.0.0.1:{ftp_server.port}"
    with execution_context.bound(public_http_origins=frozenset({approved})):
        assert downloads.download_file(url, str(dest), use_cache=False)
    assert dest.read_bytes() == ftp_server.files["/pub/PR1.fa.gz"]


def test_pinned_genome_sizes_includes_thg1243v3() -> None:
    assert PINNED_GENOME_SIZES[PR1_URL] == PR1_SIZE

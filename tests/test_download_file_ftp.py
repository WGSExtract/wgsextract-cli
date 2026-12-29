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
from typing import Any

import pytest

from wgsextract_cli.core import download_progress, execution_context, operation_signals
from wgsextract_cli.core.download_progress import (
    parse_ftp_url,
    redact_url,
    redact_urls,
)
from wgsextract_cli.core.errors import NetworkRestricted
from wgsextract_cli.core.ref_library import downloads
from wgsextract_cli.core.ref_library.catalog import PINNED_GENOME_SIZES
from wgsextract_cli.core.ref_library.download_resume import read_source

PR1_URL = "ftp://ftp.ccb.jhu.edu/pub/data/Homo_sapiens/PR1/v3.0/Assembly/PR1.fa.gz"
PR1_SIZE = 894_597_914


class LoopbackFtpServer:
    """Minimal passive-mode binary FTP server bound to 127.0.0.1."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = dict(files)
        self.mtimes: dict[str, str] = dict.fromkeys(files, "20260101000000")
        self.support_rest = True
        self.support_size = True
        self.support_mdtm = True
        self.reported_sizes: dict[str, int] = {}
        self.truncate_to: int | None = None
        self.completion_reply = "226 Transfer complete"
        self.temp_failures = 0
        self.chunk_size = 64 * 1024
        self.banner_gate: threading.Event | None = None
        self.client_connected = threading.Event()
        self.pause_after_first_chunk: threading.Event | None = None
        self.first_chunk_sent = threading.Event()
        self._lock = threading.Lock()
        self.commands: list[tuple[str, str]] = []
        self.connections = 0
        self._active_sockets: set[socket.socket] = set()
        self._handler_threads: set[threading.Thread] = set()

        owner = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                with owner._lock:
                    owner.connections += 1
                owner.client_connected.set()
                pasv_sock: socket.socket | None = None
                rest_offset = 0
                try:
                    if owner.banner_gate is not None:
                        owner.banner_gate.wait(timeout=5.0)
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
                                advertised = owner.reported_sizes.get(
                                    arg, len(owner.files[arg])
                                )
                                self._send(f"213 {advertised}")
                            else:
                                self._send("550 File not found")
                        elif cmd_upper == "MDTM":
                            if not owner.support_mdtm:
                                self._send("502 MDTM not implemented")
                            elif arg in owner.files and arg in owner.mtimes:
                                self._send(f"213 {owner.mtimes[arg]}")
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

            def process_request(self, request: Any, client_address: Any) -> None:
                # Register the accepted socket and handler thread in the accept
                # loop BEFORE starting the thread so teardown can never miss it.
                thread = threading.Thread(
                    target=self.process_request_thread,
                    args=(request, client_address),
                    daemon=True,
                )
                with owner._lock:
                    owner._active_sockets.add(request)
                    owner._handler_threads.add(thread)
                thread.start()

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
        # 1. Stop accepting new connections first.
        self._server.shutdown()
        # 2. Release any paused handlers.
        if self.banner_gate is not None:
            self.banner_gate.set()
        if self.pause_after_first_chunk is not None:
            self.pause_after_first_chunk.set()
        # 3. Close all active client, passive, and data sockets.
        with self._lock:
            sockets = list(self._active_sockets)
            self._active_sockets.clear()
            handlers = list(self._handler_threads)
            self._handler_threads.clear()
        for sock in sockets:
            with suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            with suppress(OSError):
                sock.close()
        # 4. Join all handler threads cleanly before closing the server socket.
        for handler in handlers:
            handler.join(timeout=2.0)
            assert not handler.is_alive(), (
                f"FTP handler thread {handler.name} did not exit cleanly"
            )
        self._server.server_close()
        self._thread.join(timeout=2.0)
        assert not self._thread.is_alive(), "FTP server thread did not exit cleanly"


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
    assert ("MDTM", "/pub/PR1.fa.gz") in ftp_server.commands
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

    # Second run sees matching MDTM + SIZE and resumes via REST <offset>.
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


def test_ftp_same_length_replacement_with_new_mdtm_restarts_from_byte_zero(
    ftp_server: LoopbackFtpServer, tmp_path: Path
) -> None:
    old_payload = ftp_server.files["/pub/PR1.fa.gz"]
    new_payload = bytes((i + 17) % 251 for i in range(len(old_payload)))
    assert len(new_payload) == len(old_payload)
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
    assert 0 < len(partial.read_bytes()) < len(old_payload)

    # Replace file with a same-length revision and newer MDTM.
    ftp_server.files["/pub/PR1.fa.gz"] = new_payload
    ftp_server.mtimes["/pub/PR1.fa.gz"] = "20260201000000"
    ftp_server.commands.clear()

    assert downloads.download_file(url, str(dest), use_cache=False)
    assert dest.read_bytes() == new_payload
    assert not any(cmd == "REST" for cmd, _ in ftp_server.commands)


def test_ftp_recent_whole_second_mdtm_restarts_unpinned_to_prevent_same_second_splice(
    ftp_server: LoopbackFtpServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime

    old_payload = ftp_server.files["/pub/PR1.fa.gz"]
    new_payload = bytes((i + 37) % 251 for i in range(len(old_payload)))
    now = datetime(2026, 1, 1, tzinfo=UTC)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz is not None else now.replace(tzinfo=None)

    monkeypatch.setattr(downloads, "datetime", FrozenDatetime)
    recent_mdtm = now.strftime("%Y%m%d%H%M%S")
    ftp_server.mtimes["/pub/PR1.fa.gz"] = recent_mdtm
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
    assert 0 < len(partial.read_bytes()) < len(old_payload)

    # Same-second rewrite with identical whole-second MDTM must NOT REST-splice.
    ftp_server.files["/pub/PR1.fa.gz"] = new_payload
    ftp_server.commands.clear()
    assert downloads.download_file(url, str(dest), use_cache=False)
    assert dest.read_bytes() == new_payload
    assert not any(cmd == "REST" for cmd, _ in ftp_server.commands)


def test_ftp_fractional_mdtm_same_second_distinguishes_revisions(
    ftp_server: LoopbackFtpServer, tmp_path: Path
) -> None:
    old_payload = ftp_server.files["/pub/PR1.fa.gz"]
    new_payload = bytes((i + 53) % 251 for i in range(len(old_payload)))
    url = ftp_server.url_for("/pub/PR1.fa.gz")
    dest = tmp_path / "PR1.fa.gz"
    ftp_server.chunk_size = 64 * 1024
    ftp_server.mtimes["/pub/PR1.fa.gz"] = "20260101000000.1"

    cancel = threading.Event()
    assert not downloads.download_file(
        url,
        str(dest),
        progress_callback=lambda done, total, speed: cancel.set(),
        cancel_event=cancel,
        use_cache=False,
    )

    # Same second, different fractional digit (.1 -> .2): MUST NOT splice via REST.
    ftp_server.files["/pub/PR1.fa.gz"] = new_payload
    ftp_server.mtimes["/pub/PR1.fa.gz"] = "20260101000000.2"
    ftp_server.commands.clear()

    assert downloads.download_file(url, str(dest), use_cache=False)
    assert dest.read_bytes() == new_payload
    assert not any(cmd == "REST" for cmd, _ in ftp_server.commands)


def test_ftp_pin_only_append_clears_stale_mdtm_validator_before_appending(
    ftp_server: LoopbackFtpServer, tmp_path: Path
) -> None:
    rev_a = ftp_server.files["/pub/PR1.fa.gz"]
    rev_b = bytes((i + 71) % 251 for i in range(len(rev_a)))
    url = ftp_server.url_for("/pub/PR1.fa.gz")
    dest = tmp_path / "PR1.fa.gz"
    partial = tmp_path / "PR1.fa.gz.partial"
    ftp_server.chunk_size = 64 * 1024
    ftp_server.mtimes["/pub/PR1.fa.gz"] = "20260101000000"

    # 1. Start downloading Rev A and cancel after chunk 1 -> records Rev A's MDTM.
    cancel_a = threading.Event()
    assert not downloads.download_file(
        url,
        str(dest),
        progress_callback=lambda done, total, speed: cancel_a.set(),
        cancel_event=cancel_a,
        use_cache=False,
    )
    recorded_a = read_source(partial)
    assert recorded_a is not None and recorded_a[1].mdtm == "20260101000000"

    # 2. Server stops answering MDTM and serves Rev B; an interrupted pin-only
    #    append MUST clear Rev A's stale MDTM before appending bytes.
    ftp_server.support_mdtm = False
    ftp_server.files["/pub/PR1.fa.gz"] = rev_b
    cancel_b = threading.Event()
    assert not downloads.download_file(
        url,
        str(dest),
        progress_callback=lambda done, total, speed: cancel_b.set(),
        cancel_event=cancel_b,
        expected_sha256=hashlib.sha256(rev_b).hexdigest(),
        use_cache=False,
    )
    recorded_mixed = read_source(partial)
    assert recorded_mixed is not None
    assert recorded_mixed[1].mdtm == ""
    assert recorded_mixed[1].last_modified == ""
    assert recorded_mixed[1].validator == ""

    # 3. Even if the server later advertises Rev A's original MDTM again, an
    #    unpinned download MUST restart from byte 0 rather than trust the mixed
    #    partial.
    ftp_server.support_mdtm = True
    ftp_server.files["/pub/PR1.fa.gz"] = rev_a
    ftp_server.mtimes["/pub/PR1.fa.gz"] = "20260101000000"
    ftp_server.commands.clear()

    assert downloads.download_file(url, str(dest), use_cache=False)
    assert dest.read_bytes() == rev_a
    assert not any(cmd == "REST" for cmd, _ in ftp_server.commands)


def test_ftp_without_mdtm_restarts_unpinned_and_resumes_with_expected_sha256(
    ftp_server: LoopbackFtpServer, tmp_path: Path
) -> None:
    old_payload = ftp_server.files["/pub/PR1.fa.gz"]
    new_payload = bytes((i + 31) % 251 for i in range(len(old_payload)))
    url = ftp_server.url_for("/pub/PR1.fa.gz")
    ftp_server.support_mdtm = False
    ftp_server.chunk_size = 64 * 1024

    # 1. Without MDTM or expected_sha256, resume is refused so same-length
    #    replacements can never be spliced.
    dest_unpinned = tmp_path / "unpinned.fa.gz"
    cancel = threading.Event()
    assert not downloads.download_file(
        url,
        str(dest_unpinned),
        progress_callback=lambda done, total, speed: cancel.set(),
        cancel_event=cancel,
        use_cache=False,
    )
    ftp_server.files["/pub/PR1.fa.gz"] = new_payload
    ftp_server.commands.clear()
    assert downloads.download_file(url, str(dest_unpinned), use_cache=False)
    assert dest_unpinned.read_bytes() == new_payload
    assert not any(cmd == "REST" for cmd, _ in ftp_server.commands)

    # 2. With an independent expected_sha256 pin, REST resume is allowed because
    #    commit() verifies the whole-file digest before publication.
    dest_pinned = tmp_path / "pinned.fa.gz"
    expected_sha = hashlib.sha256(new_payload).hexdigest()
    cancel2 = threading.Event()
    assert not downloads.download_file(
        url,
        str(dest_pinned),
        progress_callback=lambda done, total, speed: cancel2.set(),
        cancel_event=cancel2,
        expected_sha256=expected_sha,
        use_cache=False,
    )
    kept_len = len((tmp_path / "pinned.fa.gz.partial").read_bytes())
    ftp_server.commands.clear()
    assert downloads.download_file(
        url,
        str(dest_pinned),
        expected_sha256=expected_sha,
        use_cache=False,
    )
    assert dest_pinned.read_bytes() == new_payload
    assert ("REST", str(kept_len)) in ftp_server.commands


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


@pytest.mark.parametrize("cancel_kind", ["token", "event"])
def test_ftp_cancellation_during_withheld_greeting_banner(
    ftp_server: LoopbackFtpServer, tmp_path: Path, cancel_kind: str
) -> None:
    dest = tmp_path / "PR1.fa.gz"
    banner_gate = threading.Event()
    ftp_server.banner_gate = banner_gate
    cancel_obj: operation_signals.CancelToken | threading.Event = (
        operation_signals.CancelToken() if cancel_kind == "token" else threading.Event()
    )

    outcome: list[bool] = []

    def run() -> None:
        outcome.append(
            downloads.download_file(
                ftp_server.url_for("/pub/PR1.fa.gz"),
                str(dest),
                cancel_event=cancel_obj,
                use_cache=False,
            )
        )

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    try:
        assert ftp_server.client_connected.wait(timeout=5.0)
        if isinstance(cancel_obj, operation_signals.CancelToken):
            cancel_obj.cancel()
        else:
            cancel_obj.set()
        worker.join(timeout=3.0)
        assert not worker.is_alive()
    finally:
        banner_gate.set()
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


def test_ftp_non_226_completion_fails_closed_across_retries(
    ftp_server: LoopbackFtpServer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dest = tmp_path / "PR1.fa.gz"
    monkeypatch.setattr(downloads, "DOWNLOAD_ATTEMPTS", 2)
    ftp_server.completion_reply = "426 Connection closed; transfer aborted"

    assert not downloads.download_file(
        ftp_server.url_for("/pub/PR1.fa.gz"),
        str(dest),
        use_cache=False,
    )
    assert not dest.exists()
    retr_calls = [cmd for cmd, _ in ftp_server.commands if cmd == "RETR"]
    assert len(retr_calls) == 2
    assert not any(cmd == "REST" for cmd, _ in ftp_server.commands)


def test_ftp_oversized_transfer_aborts_before_writing_excess_bytes(
    ftp_server: LoopbackFtpServer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dest = tmp_path / "PR1.fa.gz"
    partial = tmp_path / "PR1.fa.gz.partial"
    advertised_size = 4096
    ftp_server.files["/pub/oversized.fa.gz"] = b"A" * (128 * 1024)
    ftp_server.mtimes["/pub/oversized.fa.gz"] = "20260101000000"
    ftp_server.reported_sizes["/pub/oversized.fa.gz"] = advertised_size
    ftp_server.chunk_size = 2048
    monkeypatch.setattr(downloads, "DOWNLOAD_ATTEMPTS", 2)

    observed_done: list[int] = []
    ok = downloads.download_file(
        ftp_server.url_for("/pub/oversized.fa.gz"),
        str(dest),
        progress_callback=lambda done, total, speed: observed_done.append(done),
        use_cache=False,
    )

    assert not ok
    assert not dest.exists()
    assert not partial.exists()
    assert all(done <= advertised_size for done in observed_done)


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
        "ftp://%3127.0.0.1:{port}/pub/PR1.fa.gz",
        "ftp://[fe80::1%25eth0]:{port}/pub/PR1.fa.gz",
        "ftp://[fe80::1%eth0]:{port}/pub/PR1.fa.gz",
        "ftp://127.0.0.1:/pub/PR1.fa.gz",
        "ftp://127.0.0.1:021/pub/PR1.fa.gz",
        "ftp://127.0.0.1:{port}/pub/PR1.fa.gz?",
        "ftp://127.0.0.1:{port}/pub/PR1.fa.gz#",
        "ftp://127.0.0.1:{port}/pub/PR1.fa.gz?x=1",
    ],
)
def test_ftp_rejects_malformed_and_crlf_injection_urls_before_connecting(
    ftp_server: LoopbackFtpServer,
    tmp_path: Path,
    bad_url: str,
) -> None:
    dest = tmp_path / "PR1.fa.gz"
    url = bad_url.format(port=ftp_server.port)

    with pytest.raises(ValueError, match=r"Invalid (?:FTP )?download URL"):
        downloads.download_file(url, str(dest), use_cache=False)

    with pytest.raises(ValueError, match="Invalid FTP download URL"):
        parse_ftp_url(url, allow_credentials=False)

    assert ftp_server.connections == 0
    assert not dest.exists()


@pytest.mark.parametrize(
    ("raw_url", "secrets"),
    [
        (
            "ftp://secretuser:top\r\nsecretpass@127.0.0.1:{port}/pub/PR1.fa.gz",
            ("secretuser", "secretpass", "top\r\n"),
        ),
        (
            "ftp://alice:two words\r\nrest@127.0.0.1:{port}/pub/PR1.fa.gz",
            ("alice", "two words", "rest"),
        ),
    ],
)
def test_ftp_crlf_split_credentials_never_leak_in_errors_or_redaction(
    ftp_server: LoopbackFtpServer,
    tmp_path: Path,
    raw_url: str,
    secrets: tuple[str, ...],
) -> None:
    url = raw_url.format(port=ftp_server.port)
    dest = tmp_path / "PR1.fa.gz"

    with pytest.raises(ValueError) as exc_info:
        downloads.download_file(url, str(dest), use_cache=False)

    for text in (
        str(exc_info.value),
        redact_url(url),
        redact_urls(url),
        redact_urls(f"Downloading {url} -> {dest}", sources=iter([url])),
    ):
        for secret in secrets:
            assert secret not in text
    assert ftp_server.connections == 0


def test_redact_urls_preserves_one_shot_sources_iterator() -> None:
    url = (
        "ftp://alice:two words\r\nrest@example.test/pub/file.fa.gz?token= private-token"
    )
    # A one-shot iterator must scrub both full control-bearing URLs (including
    # whitespace-bearing query tails through EOL) and echoed credential pieces.
    scrubbed = redact_urls(
        f"URL={url} user=alice",
        sources=iter([url]),
    )
    assert "alice" not in scrubbed
    assert "two words" not in scrubbed
    assert "rest" not in scrubbed
    assert "private-token" not in scrubbed
    # Without sources, split-userinfo URLs still scrub signed query tails through EOL.
    direct = redact_urls(f"URL={url}\nnext line ok")
    assert "alice" not in direct
    assert "private-token" not in direct
    assert "next line ok" in direct
    # Single-pass O(N) scan does not go quadratic on repeated matches on one line.
    hostile = "ftp://" + ("\r\n" * 4000) + "example.test/pub/file.fa.gz"
    assert isinstance(redact_urls(hostile), str)
    many_same_line = " ".join(f"ftp://u\x00p@h/f?t={i}" for i in range(1000))
    redacted_many = redact_urls(many_same_line)
    assert "u\x00p" not in redacted_many
    assert redacted_many.count("<redacted-url>") == 1000
    failed_candidates = ("a+" * 20_000) + "\x00"
    assert redact_urls(failed_candidates) == failed_candidates
    after_dash = redact_urls(
        "-ftp://alice:secret\r\nrest@example.test/pub/file.fa.gz?sig=tok"
    )
    assert "alice" not in after_dash
    assert "secret" not in after_dash
    assert "tok" not in after_dash
    assert after_dash == "-<redacted-url>"


def test_ftp_enforces_public_download_origins_without_touching_existing_partial(
    ftp_server: LoopbackFtpServer, tmp_path: Path
) -> None:
    dest = tmp_path / "PR1.fa.gz"
    partial = tmp_path / "PR1.fa.gz.partial"
    source = tmp_path / "PR1.fa.gz.partial.source"
    sentinel_partial = b"pre-existing-partial-from-other-source"
    sentinel_source = b'{"url_sha256":"0000000000000000","size":999}\n'
    partial.write_bytes(sentinel_partial)
    source.write_bytes(sentinel_source)

    url = ftp_server.url_for("/pub/PR1.fa.gz")
    with execution_context.bound(
        public_http_origins=frozenset({"ftp://other.example"})
    ):
        with pytest.raises(NetworkRestricted, match="outside the approved public"):
            downloads.download_file(url, str(dest), use_cache=False)

    assert ftp_server.connections == 0
    assert not dest.exists()
    assert partial.read_bytes() == sentinel_partial
    assert source.read_bytes() == sentinel_source

    approved = f"ftp://127.0.0.1:{ftp_server.port}"
    cred_url = f"ftp://user:pass@127.0.0.1:{ftp_server.port}/pub/PR1.fa.gz"
    with execution_context.bound(public_http_origins=frozenset({approved})):
        with pytest.raises(NetworkRestricted, match="embedded URL credentials"):
            downloads.download_file(cred_url, str(dest), use_cache=False)

    assert ftp_server.connections == 0
    assert partial.read_bytes() == sentinel_partial
    assert source.read_bytes() == sentinel_source

    with execution_context.bound(public_http_origins=frozenset({approved})):
        assert downloads.download_file(url, str(dest), use_cache=False)
    assert dest.read_bytes() == ftp_server.files["/pub/PR1.fa.gz"]


def test_pinned_genome_sizes_includes_thg1243v3() -> None:
    assert PINNED_GENOME_SIZES[PR1_URL] == PR1_SIZE


def test_connect_deadline_bounds_dns_resolution(monkeypatch):
    release = threading.Event()
    completed = threading.Event()
    errors = []
    original = socket.getaddrinfo

    def resolve(*args, **kwargs):
        release.wait(5)
        return original(*args, **kwargs)

    def connect():
        try:
            downloads._connect_cancellable_tcp(
                "127.0.0.1",
                9,
                time.monotonic() + 0.1,
                None,
                on_socket=lambda sock: None,
            )
        except OSError as error:
            errors.append(error)
        finally:
            completed.set()

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    worker = threading.Thread(target=connect)
    worker.start()
    try:
        assert completed.wait(2), "connect must finish while DNS is still blocked"
        assert len(errors) == 1
        assert isinstance(errors[0], TimeoutError)
    finally:
        release.set()
        worker.join(5)


def test_post_connect_cancellation_closes_socket(monkeypatch):
    cancel = threading.Event()
    opened = []

    class CancelOnTimeoutSocket(socket.socket):
        def settimeout(self, timeout):
            super().settimeout(timeout)
            opened.append(self)
            cancel.set()

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        monkeypatch.setattr(socket, "socket", CancelOnTimeoutSocket)
        ftp = downloads._CancellableFTP(timeout=1, cancel_event=cancel)
        try:
            with pytest.raises(downloads.DownloadCancelled):
                ftp._connect_socket("ctrl", "127.0.0.1", listener.getsockname()[1], 1)
            assert len(opened) == 1
            assert opened[0].fileno() == -1
            assert ftp._active_sockets["ctrl"] is None
        finally:
            for sock in opened:
                sock.close()

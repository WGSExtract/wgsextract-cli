"""Regression tests for deterministic photo/thumbnail handle closing (#2405)."""

from __future__ import annotations

import http.client
import io
import os
import threading
import zlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, BinaryIO
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest

from tests.server_helpers import TOKEN, Client, _serve
from tests.server_helpers import work as work
from wgsextract_cli.core.photo_thumbnails import thumbnail_cache_dir
from wgsextract_cli.server import http_api as http_api_mod
from wgsextract_cli.server import library_photo as library_photo_mod
from wgsextract_cli.server.viewer_files import CHUNK_BYTES

PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _make_jpeg(image_mod: Any, width: int = 320, height: int = 240) -> bytes:
    img = image_mod.new("RGB", (width, height), (40, 120, 200))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def _make_large_png(min_bytes: int) -> bytes:
    """Create a valid PNG larger than ``min_bytes`` so streaming spans multiple chunks."""
    # Append a valid PNG tEXt ancillary chunk before IEND to pad deterministically.
    iend_index = PNG_BYTES.rindex(b"\x00\x00\x00\x00IEND")
    payload = b"pad\x00" + (b"A" * min_bytes)
    chunk_type = b"tEXt"
    crc = zlib.crc32(chunk_type + payload) & 0xFFFFFFFF
    chunk = (
        len(payload).to_bytes(4, "big") + chunk_type + payload + crc.to_bytes(4, "big")
    )
    return PNG_BYTES[:iend_index] + chunk + PNG_BYTES[iend_index:]


def _raw_http(
    client: Client,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    url = urlsplit(client.url)
    conn = http.client.HTTPConnection(url.hostname or "127.0.0.1", url.port, timeout=15)
    req_headers: dict[str, str] = {"Authorization": f"Bearer {TOKEN}"}
    if headers:
        req_headers.update(headers)
    try:
        conn.request(method, f"/v1{path}", headers=req_headers)
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, data
    finally:
        conn.close()


def _open_fds_under(*roots: Path) -> list[Path]:
    """Return open `/proc/self/fd` targets under any of ``roots`` on Linux."""
    fd_dir = Path("/proc/self/fd")
    if not fd_dir.is_dir():
        return []
    resolved = [root.resolve() for root in roots]
    matches: list[Path] = []
    for entry in fd_dir.iterdir():
        try:
            raw = os.readlink(entry)
        except OSError:
            continue
        target = Path(raw.removesuffix(" (deleted)"))
        for root in resolved:
            if target == root or target.is_relative_to(root):
                matches.append(target)
                break
    return matches


class _TrackedFile:
    def __init__(self, inner: BinaryIO, on_close: Callable[[], None]) -> None:
        self._inner = inner
        self._on_close = on_close
        self._closed = False

    def close(self) -> None:
        try:
            self._inner.close()
        finally:
            if not self._closed:
                self._closed = True
                self._on_close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def __enter__(self) -> _TrackedFile:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


class _HandleTracker:
    """Track every OS file/directory handle opened under watched roots via os.open."""

    def __init__(self, *roots: Path) -> None:
        self._roots = tuple(root.resolve() for root in roots)
        self._lock = threading.Lock()
        self._open: dict[int, Path] = {}
        self._dirs: dict[int, Path] = {}

    def _matches(self, path: Path) -> bool:
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        return any(
            resolved == root or resolved.is_relative_to(root) for root in self._roots
        )

    def open_paths(self) -> list[Path]:
        with self._lock:
            return list(self._open.values())

    @contextmanager
    def track(self) -> Iterator[_HandleTracker]:
        real_open = os.open
        real_close = os.close
        real_dup = os.dup
        real_fdopen = os.fdopen

        def tracked_open(
            path: Any, flags: int, mode: int = 0o777, *, dir_fd: int | None = None
        ) -> int:
            fd = (
                real_open(path, flags, mode)
                if dir_fd is None
                else real_open(path, flags, mode, dir_fd=dir_fd)
            )
            raw = os.fsdecode(path)
            candidate: Path | None = None
            with self._lock:
                if dir_fd is not None and dir_fd in self._dirs:
                    candidate = (
                        self._dirs[dir_fd] if raw == "." else self._dirs[dir_fd] / raw
                    )
                elif dir_fd is None:
                    candidate = Path(raw)
                if candidate is not None:
                    self._dirs[fd] = candidate
                    if self._matches(candidate):
                        self._open[fd] = candidate
            return fd

        def tracked_dup(fd: int) -> int:
            new_fd = real_dup(fd)
            with self._lock:
                if fd in self._dirs:
                    self._dirs[new_fd] = self._dirs[fd]
                if fd in self._open:
                    self._open[new_fd] = self._open[fd]
            return new_fd

        def tracked_close(fd: int) -> None:
            try:
                real_close(fd)
            finally:
                with self._lock:
                    self._open.pop(fd, None)
                    self._dirs.pop(fd, None)

        def tracked_fdopen(fd: int, *args: Any, **kwargs: Any) -> Any:
            file_obj = real_fdopen(fd, *args, **kwargs)
            if not kwargs.get("closefd", True):
                return file_obj
            with self._lock:
                is_tracked = fd in self._open
                if not is_tracked:
                    self._dirs.pop(fd, None)
            if not is_tracked:
                return file_obj

            def release() -> None:
                with self._lock:
                    self._open.pop(fd, None)
                    self._dirs.pop(fd, None)

            return _TrackedFile(file_obj, release)

        supports_dir_fd = (
            (os.supports_dir_fd - {real_open}) | {tracked_open}
            if real_open in os.supports_dir_fd
            else os.supports_dir_fd
        )
        with (
            patch.object(os, "open", tracked_open),
            patch.object(os, "close", tracked_close),
            patch.object(os, "dup", tracked_dup),
            patch.object(os, "fdopen", tracked_fdopen),
            patch.object(os, "supports_dir_fd", supports_dir_fd),
        ):
            yield self


class _WFileProxy:
    def __init__(self, inner: Any, on_body_write: Callable[[int], None]) -> None:
        self._inner = inner
        self._on_body_write = on_body_write

    def write(self, data: Any) -> Any:
        result = self._inner.write(data)
        self._on_body_write(len(data))
        return result

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _PostSendGate:
    """Pause the HTTP handler right after the final response bytes hit the socket.

    Reproduces deterministically across OSes the exact scheduling window where
    a client receives a completed photo response before the server thread exits
    the route handler (which caused Windows WinError 32 on immediate unlink).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active = False
        self._sent = threading.Event()
        self._release = threading.Event()
        self._release.set()

    @contextmanager
    def pause_after_send(self) -> Iterator[threading.Event]:
        with self._lock:
            self._sent.clear()
            self._release.clear()
            self._active = True
        try:
            yield self._sent
        finally:
            with self._lock:
                self._active = False
                self._release.set()

    def _gate_if_active(self) -> None:
        with self._lock:
            if not self._active:
                return
            self._active = False
            self._sent.set()
            release = self._release
        release.wait(timeout=5)

    @contextmanager
    def install(self) -> Iterator[_PostSendGate]:
        handler_cls = http_api_mod.Handler
        real_setup = handler_cls.setup
        real_finish = handler_cls.finish
        real_send_response_only = handler_cls.send_response_only
        real_send_header = handler_cls.send_header
        real_end_headers = handler_cls.end_headers
        real_abort_response = handler_cls.abort_response
        states: dict[int, dict[str, Any]] = {}
        states_lock = threading.Lock()
        gate = self

        def _fresh_state() -> dict[str, Any]:
            return {
                "status": 0,
                "content_length": None,
                "body_written": 0,
                "in_headers": False,
                "photo": False,
            }

        def _state(handler: Any) -> dict[str, Any]:
            key = id(handler)
            with states_lock:
                return states.setdefault(key, _fresh_state())

        def setup(self: Any) -> None:
            real_setup(self)
            with states_lock:
                state = _fresh_state()
                states[id(self)] = state

            def on_write(size: int) -> None:
                if (
                    state["photo"]
                    and not state["in_headers"]
                    and state["content_length"] is not None
                ):
                    state["body_written"] += size
                    if state["body_written"] >= state["content_length"]:
                        gate._gate_if_active()

            self.wfile = _WFileProxy(self.wfile, on_write)

        def finish(self: Any) -> None:
            try:
                real_finish(self)
            finally:
                with states_lock:
                    states.pop(id(self), None)

        def send_response_only(
            self: Any, code: int, message: str | None = None
        ) -> None:
            state = _state(self)
            state["status"] = code
            state["content_length"] = None
            state["body_written"] = 0
            state["photo"] = "/photo" in getattr(self, "path", "")
            real_send_response_only(self, code, message)

        def send_header(self: Any, keyword: str, value: str) -> None:
            if keyword.lower() == "content-length":
                _state(self)["content_length"] = int(value)
            real_send_header(self, keyword, value)

        def end_headers(self: Any) -> None:
            state = _state(self)
            state["in_headers"] = True
            try:
                real_end_headers(self)
            finally:
                state["in_headers"] = False
            if (
                state["photo"]
                and state["status"] >= 200
                and (
                    self.command == "HEAD"
                    or state["status"] == 304
                    or state["content_length"] == 0
                )
            ):
                gate._gate_if_active()

        def abort_response(self: Any) -> None:
            state = _state(self)
            real_abort_response(self)
            if state["photo"]:
                gate._gate_if_active()

        with (
            patch.object(handler_cls, "setup", setup),
            patch.object(handler_cls, "finish", finish),
            patch.object(handler_cls, "send_response_only", send_response_only),
            patch.object(handler_cls, "send_header", send_header),
            patch.object(handler_cls, "end_headers", end_headers),
            patch.object(handler_cls, "abort_response", abort_response),
        ):
            yield self


def _setup_person(
    client: Client, work: Path, name: str, filename: str, data: bytes
) -> tuple[Path, str]:
    person_dir = work / name
    person_dir.mkdir(exist_ok=True)
    (person_dir / f"{name.lower()}.bam").write_bytes(b"fixture")
    (person_dir / filename).write_bytes(data)
    status, library = client.request("GET", "/library")
    assert status == 200
    [person] = [p for p in library["people"] if p["name"] == name]
    return person_dir, person["id"]


def test_2405_photo_get_head_and_304_close_handles_before_response_completes(
    tmp_path: Path, work: Path
) -> None:
    cache_root = thumbnail_cache_dir(tmp_path / "state")
    gate = _PostSendGate()
    tracker = _HandleTracker(work, cache_root)
    with (
        gate.install(),
        tracker.track(),
        _serve(tmp_path, [work], browse_roots=[work]) as client,
    ):
        # Small photo (single chunk <= CHUNK_BYTES)
        ada_dir, ada_id = _setup_person(client, work, "Ada", "Ada.png", PNG_BYTES)

        with gate.pause_after_send() as sent:
            code, headers, body = _raw_http(
                client, "GET", f"/library/people/{ada_id}/photo"
            )
            assert code == 200 and body
            assert sent.wait(timeout=5)
            assert tracker.open_paths() == []
            assert _open_fds_under(ada_dir, cache_root) == []

        with gate.pause_after_send() as sent:
            code, _, body = _raw_http(client, "HEAD", f"/library/people/{ada_id}/photo")
            assert code == 200 and body == b""
            assert sent.wait(timeout=5)
            assert tracker.open_paths() == []
            assert _open_fds_under(ada_dir, cache_root) == []

        for method in ("GET", "HEAD"):
            with gate.pause_after_send() as sent:
                code, _, body = _raw_http(
                    client,
                    method,
                    f"/library/people/{ada_id}/photo",
                    headers={"If-None-Match": headers["etag"]},
                )
                assert code == 304 and body == b""
                assert sent.wait(timeout=5)
                assert tracker.open_paths() == []
                assert _open_fds_under(ada_dir, cache_root) == []

        # Deleting the person folder right after HEAD must succeed while the
        # handler is still paused immediately post-send (exact #2405 race).
        with gate.pause_after_send() as sent:
            code, _, _ = _raw_http(client, "HEAD", f"/library/people/{ada_id}/photo")
            assert code == 200
            assert sent.wait(timeout=5)
            assert tracker.open_paths() == []
            assert _open_fds_under(ada_dir, cache_root) == []
            for child in ada_dir.iterdir():
                child.unlink()
            ada_dir.rmdir()


def test_2405_multichunk_stream_and_abort_close_handles_before_response_completes(
    tmp_path: Path, work: Path
) -> None:
    large_png = _make_large_png(CHUNK_BYTES * 2 + 1024)
    assert len(large_png) > CHUNK_BYTES * 2
    cache_root = thumbnail_cache_dir(tmp_path / "state")
    gate = _PostSendGate()
    tracker = _HandleTracker(work, cache_root)

    with (
        gate.install(),
        tracker.track(),
        _serve(tmp_path, [work], browse_roots=[work]) as client,
    ):
        grace_dir, grace_id = _setup_person(
            client, work, "Grace", "Grace.png", large_png
        )
        photo_path = grace_dir / "Grace.png"

        # Multi-chunk GET closes the handle before sending the final chunk.
        with gate.pause_after_send() as sent:
            code, _, body = _raw_http(
                client, "GET", f"/library/people/{grace_id}/photo"
            )
            assert code == 200
            assert body == large_png
            assert sent.wait(timeout=5)
            assert tracker.open_paths() == []
            assert _open_fds_under(grace_dir, cache_root) == []

        # Multi-chunk thumbnail fallback when no encoder is installed also streams
        # and closes the handle before sending the final chunk.
        with (
            patch.object(library_photo_mod, "has_thumbnail_encoder", lambda: False),
            gate.pause_after_send() as sent,
        ):
            code, _, body = _raw_http(
                client, "GET", f"/library/people/{grace_id}/photo?size=64"
            )
            assert code == 200
            assert body == large_png
            assert sent.wait(timeout=5)
            assert tracker.open_paths() == []
            assert _open_fds_under(grace_dir, cache_root) == []

        # Mid-stream file change closes the handle before aborting the socket.
        real_open_photo = library_photo_mod.open_person_photo

        @contextmanager
        def mutating_open(
            folder: Path, detected: Any, *, allowed: Any = None
        ) -> Iterator[tuple[Any, Any]]:
            with real_open_photo(folder, detected, allowed=allowed) as (file, info):
                reads = 0
                real_read = file.read

                class _MutateAfterFirstChunk:
                    def read(self, size: int = -1) -> bytes:
                        nonlocal reads
                        data = real_read(size)
                        reads += 1
                        # Read 1 is sniff; read 2 is first streaming chunk -> mutate on disk.
                        if reads == 2:
                            photo_path.write_bytes(large_png + b"X")
                        return data

                    def __getattr__(self, name: str) -> Any:
                        return getattr(file, name)

                yield _MutateAfterFirstChunk(), info

        with (
            patch.object(library_photo_mod, "open_person_photo", mutating_open),
            gate.pause_after_send() as sent,
        ):
            with pytest.raises(http.client.IncompleteRead):
                _raw_http(client, "GET", f"/library/people/{grace_id}/photo")
            assert sent.wait(timeout=5)
            assert tracker.open_paths() == []
            assert _open_fds_under(grace_dir, cache_root) == []

        # Deleting the folder immediately afterwards succeeds cleanly.
        for child in grace_dir.iterdir():
            child.unlink()
        grace_dir.rmdir()


def test_2405_thumbnail_miss_hit_fallback_and_errors_close_all_handles(
    tmp_path: Path, work: Path
) -> None:
    image_mod = pytest.importorskip("PIL.Image")
    jpeg = _make_jpeg(image_mod, 400, 300)
    cache_root = thumbnail_cache_dir(tmp_path / "state")
    gate = _PostSendGate()
    tracker = _HandleTracker(work, cache_root)
    handles_during_decode: list[list[Path]] = []
    real_generate = library_photo_mod.generate_thumbnail

    def spy_generate(raw: bytes, size: int) -> Any:
        handles_during_decode.append(tracker.open_paths())
        return real_generate(raw, size)

    with (
        gate.install(),
        tracker.track(),
        patch.object(library_photo_mod, "generate_thumbnail", spy_generate),
        _serve(tmp_path, [work], browse_roots=[work]) as client,
    ):
        linus_dir, linus_id = _setup_person(client, work, "Linus", "Linus.jpg", jpeg)

        # 1. Thumbnail cache miss: handle is closed even before Pillow decode runs,
        # and both original + cache handles are closed before response completes.
        with gate.pause_after_send() as sent:
            code, headers, body = _raw_http(
                client, "GET", f"/library/people/{linus_id}/photo?size=64"
            )
            assert code == 200 and body
            assert headers["etag"].endswith('-t64"')
            assert sent.wait(timeout=5)
            assert handles_during_decode == [[]]
            assert tracker.open_paths() == []
            assert _open_fds_under(linus_dir, cache_root) == []

        # 2. Thumbnail cache hit (GET, HEAD, 304).
        for method, extra_headers, expected_code in (
            ("GET", None, 200),
            ("HEAD", None, 200),
            ("GET", {"If-None-Match": headers["etag"]}, 304),
            ("HEAD", {"If-None-Match": headers["etag"]}, 304),
        ):
            with gate.pause_after_send() as sent:
                code, _, _ = _raw_http(
                    client,
                    method,
                    f"/library/people/{linus_id}/photo?size=64",
                    headers=extra_headers,
                )
                assert code == expected_code
                assert sent.wait(timeout=5)
                assert tracker.open_paths() == []
                assert _open_fds_under(linus_dir, cache_root) == []

        # 3. Thumbnail decode-failure fallback to original bytes.
        broken_jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 64
        (linus_dir / "Linus.jpg").write_bytes(broken_jpeg)
        for method in ("GET", "HEAD"):
            with gate.pause_after_send() as sent:
                code, _, body = _raw_http(
                    client, method, f"/library/people/{linus_id}/photo?size=64"
                )
                assert code == 200
                if method == "GET":
                    assert body == broken_jpeg
                assert sent.wait(timeout=5)
                assert tracker.open_paths() == []
                assert _open_fds_under(linus_dir, cache_root) == []

        # 4. Error path (409 file_changed during sniff).
        with (
            patch.object(library_photo_mod, "sniff_image_type", lambda _: None),
            gate.pause_after_send() as sent,
        ):
            code, _, _ = _raw_http(client, "GET", f"/library/people/{linus_id}/photo")
            assert code == 409
            assert sent.wait(timeout=5)
            assert tracker.open_paths() == []
            assert _open_fds_under(linus_dir, cache_root) == []

        # 5. Renaming the person folder immediately after thumbnail serving works.
        with gate.pause_after_send() as sent:
            code, _, _ = _raw_http(
                client, "HEAD", f"/library/people/{linus_id}/photo?size=64"
            )
            assert code == 200
            assert sent.wait(timeout=5)
            assert tracker.open_paths() == []
            assert _open_fds_under(linus_dir, cache_root) == []
            renamed = work / "Linus_Renamed"
            linus_dir.rename(renamed)
            assert renamed.is_dir()


def test_2405_early_client_disconnect_releases_photo_handle(
    tmp_path: Path, work: Path
) -> None:
    large_png = _make_large_png(CHUNK_BYTES * 3 + 1024)
    cache_root = thumbnail_cache_dir(tmp_path / "state")
    tracker = _HandleTracker(work, cache_root)
    first_chunk_sent = threading.Event()
    client_closed = threading.Event()
    handler_done = threading.Event()

    handler_cls = http_api_mod.Handler
    real_setup = handler_cls.setup
    real_do_get = handler_cls.do_GET

    def pausing_setup(self: Any) -> None:
        real_setup(self)
        handler = self
        real_wfile = self.wfile
        wrote_body = False

        class _PauseAfterFirstBodyChunk:
            def write(self, data: Any) -> Any:
                nonlocal wrote_body
                result = real_wfile.write(data)
                # Skip header flushes (headers start with "HTTP/1.1 ").
                if (
                    "/photo" in getattr(handler, "path", "")
                    and not wrote_body
                    and not bytes(data).startswith(b"HTTP/")
                ):
                    wrote_body = True
                    first_chunk_sent.set()
                    client_closed.wait(timeout=5)
                return result

            def __getattr__(self, name: str) -> Any:
                return getattr(real_wfile, name)

        self.wfile = _PauseAfterFirstBodyChunk()

    def tracked_do_get(self: Any) -> None:
        is_photo = "/photo" in getattr(self, "path", "")
        try:
            real_do_get(self)
        finally:
            if is_photo:
                handler_done.set()

    with (
        tracker.track(),
        patch.object(handler_cls, "setup", pausing_setup),
        patch.object(handler_cls, "do_GET", tracked_do_get),
        _serve(tmp_path, [work], browse_roots=[work]) as client,
    ):
        ada_dir, ada_id = _setup_person(client, work, "Ada", "Ada.png", large_png)

        url = urlsplit(client.url)
        conn = http.client.HTTPConnection(
            url.hostname or "127.0.0.1", url.port, timeout=15
        )
        try:
            conn.request(
                "GET",
                f"/v1/library/people/{ada_id}/photo",
                headers={"Authorization": f"Bearer {TOKEN}"},
            )
            resp = conn.getresponse()
            assert resp.status == 200
            assert len(resp.read(1024)) == 1024
            assert first_chunk_sent.wait(timeout=5)
        finally:
            conn.close()
            client_closed.set()

        assert handler_done.wait(timeout=5)
        assert tracker.open_paths() == []
        assert _open_fds_under(ada_dir, cache_root) == []

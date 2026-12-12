"""Tests for non-fatal upload cleanup and post-cleanup detection verification."""

from __future__ import annotations

import errno
import http.client
import json
import logging
import os
import sys
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

import pytest

from tests.server_helpers import TOKEN, Client, _serve
from tests.server_helpers import work as work
from wgsextract_cli.core import _person_photo_windows as win_photo
from wgsextract_cli.core.person_photo import (
    _detect_person_photo_windows,
    _write_person_photo_windows,
    detect_person_photo,
)

JPEG_BYTES = (
    b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
)
PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _raw_http(
    client: Client,
    method: str,
    path: str,
    *,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    url = urlsplit(client.url)
    conn = http.client.HTTPConnection(url.hostname or "127.0.0.1", url.port, timeout=15)
    req_headers: dict[str, str] = {"Authorization": f"Bearer {TOKEN}"}
    if headers:
        req_headers.update(headers)
    if body is not None and "Content-Length" not in req_headers:
        req_headers["Content-Length"] = str(len(body))
    try:
        conn.request(method, f"/v1{path}", body=body, headers=req_headers)
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, data
    finally:
        conn.close()


@pytest.fixture
def client(tmp_path: Path, work: Path) -> Iterator[Client]:
    with _serve(tmp_path, [work], browse_roots=[work]) as http:
        yield http


def _setup_person_with_jpg(
    client: Client, work: Path, mtime: float
) -> tuple[Path, str, Path]:
    person_dir = work / "Ada"
    person_dir.mkdir()
    (person_dir / "sample.bam").write_bytes(b"fixture")
    old_jpg = person_dir / "person_photo.jpg"
    old_jpg.write_bytes(JPEG_BYTES)
    os.utime(old_jpg, (mtime, mtime))

    status, library = client.request("GET", "/library")
    assert status == 200
    person_id = library["people"][0]["id"]
    return person_dir, person_id, old_jpg


@pytest.mark.parametrize(
    ("cleanup_exc", "expected_status", "expected_code"),
    [
        (PermissionError("cannot delete old photo"), 403, "path_not_allowed"),
        (OSError("disk I/O error"), 500, "io_error"),
    ],
)
def test_2191_upload_cleanup_failure_with_future_leftover_returns_error(
    client: Client,
    work: Path,
    caplog: pytest.LogCaptureFixture,
    cleanup_exc: OSError,
    expected_status: int,
    expected_code: str,
) -> None:
    future_time = time.time() + 3600
    person_dir, person_id, old_jpg = _setup_person_with_jpg(client, work, future_time)
    real_unlink = os.unlink

    def fail_unlink_jpg(path: object, *args: object, **kwargs: object) -> None:
        if str(path).endswith("person_photo.jpg"):
            raise cleanup_exc
        real_unlink(path, *args, **kwargs)  # type: ignore[arg-type]

    with (
        caplog.at_level(logging.WARNING, logger="wgsextract_cli.core.person_photo"),
        patch(
            "wgsextract_cli.core.person_photo.os.unlink", side_effect=fail_unlink_jpg
        ),
    ):
        code, _, body = _raw_http(
            client,
            "POST",
            f"/library/people/{person_id}/photo",
            body=PNG_BYTES,
            headers={"Content-Type": "image/png"},
        )

    assert code == expected_status
    payload = json.loads(body)
    assert payload["error"]["code"] == expected_code
    assert (
        "older photo file could not be removed" in payload["error"]["message"].lower()
    )
    assert str(person_dir) not in payload["error"]["message"]
    assert any("person_photo.jpg" in record.getMessage() for record in caplog.records)
    assert old_jpg.exists()

    detected = detect_person_photo(person_dir, person_name="Ada")
    assert detected is not None
    assert detected.rel_path == "person_photo.jpg"


def test_2191_upload_cleanup_failure_with_equal_mtime_leftover_returns_error(
    client: Client, work: Path
) -> None:
    person_dir, person_id, old_jpg = _setup_person_with_jpg(
        client, work, time.time() - 60
    )
    real_unlink = os.unlink

    def tie_mtime_and_fail_unlink(
        path: object, *args: object, **kwargs: object
    ) -> None:
        if str(path).endswith("person_photo.jpg"):
            png_stat = (person_dir / "person_photo.png").stat()
            os.utime(old_jpg, ns=(png_stat.st_atime_ns, png_stat.st_mtime_ns))
            raise PermissionError("cannot delete old photo")
        real_unlink(path, *args, **kwargs)  # type: ignore[arg-type]

    with patch(
        "wgsextract_cli.core.person_photo.os.unlink",
        side_effect=tie_mtime_and_fail_unlink,
    ):
        code, _, body = _raw_http(
            client,
            "POST",
            f"/library/people/{person_id}/photo",
            body=PNG_BYTES,
            headers={"Content-Type": "image/png"},
        )

    assert code == 403
    payload = json.loads(body)
    assert payload["error"]["code"] == "path_not_allowed"
    assert (
        "older photo file could not be removed" in payload["error"]["message"].lower()
    )
    detected = detect_person_photo(person_dir, person_name="Ada")
    assert detected is not None
    assert detected.rel_path == "person_photo.jpg"


def test_2191_upload_cleanup_failure_with_older_leftover_returns_200(
    client: Client, work: Path
) -> None:
    person_dir, person_id, old_jpg = _setup_person_with_jpg(
        client, work, time.time() - 60
    )
    real_unlink = os.unlink

    def fail_unlink_jpg(path: object, *args: object, **kwargs: object) -> None:
        if str(path).endswith("person_photo.jpg"):
            raise PermissionError("cannot delete old photo")
        real_unlink(path, *args, **kwargs)  # type: ignore[arg-type]

    with patch(
        "wgsextract_cli.core.person_photo.os.unlink", side_effect=fail_unlink_jpg
    ):
        code, _, body = _raw_http(
            client,
            "POST",
            f"/library/people/{person_id}/photo",
            body=PNG_BYTES,
            headers={"Content-Type": "image/png"},
        )

    assert code == 200
    assert json.loads(body)["avatar"]["path"] == "person_photo.png"
    assert old_jpg.exists()
    detected = detect_person_photo(person_dir, person_name="Ada")
    assert detected is not None
    assert detected.rel_path == "person_photo.png"
    code, headers, served = _raw_http(
        client, "GET", f"/library/people/{person_id}/photo"
    )
    assert code == 200
    assert headers["content-type"] == "image/png"
    assert served == PNG_BYTES


@pytest.mark.parametrize(
    ("cleanup_exc", "expected_exc_type"),
    [
        (PermissionError("locked by viewer"), PermissionError),
        (OSError("I/O error"), OSError),
    ],
)
def test_2191_windows_cleanup_failure_with_future_leftover_raises(
    tmp_path: Path,
    cleanup_exc: OSError,
    expected_exc_type: type[OSError],
) -> None:
    person_dir = tmp_path / "Ada"
    person_dir.mkdir()
    old_jpg = person_dir / "person_photo.jpg"
    old_jpg.write_bytes(JPEG_BYTES)
    future_time = time.time() + 3600
    os.utime(old_jpg, (future_time, future_time))

    real_unlink = Path.unlink

    def fail_unlink_jpg(self: Path, missing_ok: bool = False) -> None:
        if self.name == "person_photo.jpg":
            raise cleanup_exc
        real_unlink(self, missing_ok=missing_ok)

    with (
        patch.object(Path, "unlink", fail_unlink_jpg),
        pytest.raises(
            expected_exc_type, match=r"older photo file could not be removed"
        ),
    ):
        _write_person_photo_windows(
            person_dir, PNG_BYTES, "image/png", "person_photo.png", None
        )

    detected = _detect_person_photo_windows(person_dir, ("ada",), None)
    assert detected is not None
    assert detected.rel_path == "person_photo.jpg"


def test_2191_windows_cleanup_failure_with_older_leftover_succeeds(
    tmp_path: Path,
) -> None:
    person_dir = tmp_path / "Ada"
    person_dir.mkdir()
    old_jpg = person_dir / "person_photo.jpg"
    old_jpg.write_bytes(JPEG_BYTES)
    old_time = time.time() - 60
    os.utime(old_jpg, (old_time, old_time))

    real_unlink = Path.unlink

    def fail_unlink_jpg(self: Path, missing_ok: bool = False) -> None:
        if self.name == "person_photo.jpg":
            raise PermissionError("locked by viewer")
        real_unlink(self, missing_ok=missing_ok)

    with patch.object(Path, "unlink", fail_unlink_jpg):
        saved = _write_person_photo_windows(
            person_dir, PNG_BYTES, "image/png", "person_photo.png", None
        )

    assert saved.rel_path == "person_photo.png"
    assert old_jpg.exists()
    detected = _detect_person_photo_windows(person_dir, ("ada",), None)
    assert detected is not None
    assert detected.rel_path == "person_photo.png"


def test_2191_windows_cleanup_outer_folder_change_with_future_leftover_raises(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    person_dir = tmp_path / "Ada"
    person_dir.mkdir()
    old_jpg = person_dir / "person_photo.jpg"
    old_jpg.write_bytes(JPEG_BYTES)
    future_time = time.time() + 3600
    os.utime(old_jpg, (future_time, future_time))

    moved_dir = tmp_path / "Ada_moved"
    real_scandir = os.scandir
    swapped = False

    @contextmanager
    def swap_folder_after_scandir(
        path: str | os.PathLike[str],
    ) -> Iterator[Iterator[os.DirEntry[str]]]:
        nonlocal swapped
        with real_scandir(path) as listing:
            yield listing
        if not swapped and Path(os.fsdecode(path)) == person_dir:
            swapped = True
            person_dir.rename(moved_dir)
            person_dir.mkdir()

    with ExitStack() as stack:
        stack.enter_context(
            caplog.at_level(logging.WARNING, logger="wgsextract_cli.core.person_photo")
        )
        if sys.platform == "win32":
            # Exercise the unpinned fallback explicitly; on local Windows drives
            # _pinned_windows_dir holds the folder without delete sharing.
            stack.enter_context(
                patch.object(
                    win_photo.windows_no_reparse,
                    "on_local_drive",
                    return_value=False,
                )
            )
        stack.enter_context(
            patch(
                "wgsextract_cli.core.person_photo.os.scandir",
                side_effect=swap_folder_after_scandir,
            )
        )
        stack.enter_context(
            pytest.raises(
                PermissionError, match=r"older photo file could not be removed"
            )
        )
        _write_person_photo_windows(
            person_dir, PNG_BYTES, "image/png", "person_photo.png", None
        )

    assert swapped
    assert any("folder changed" in record.getMessage() for record in caplog.records)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows local-drive pinning")
def test_2654_windows_pinned_dir_refuses_folder_rename_during_cleanup(
    tmp_path: Path,
) -> None:
    assert sys.platform == "win32"
    person_dir = tmp_path / "Ada"
    person_dir.mkdir()
    if not win_photo.windows_no_reparse.on_local_drive(person_dir):
        pytest.skip("Test directory is not on a local Windows drive")
    old_jpg = person_dir / "person_photo.jpg"
    old_jpg.write_bytes(JPEG_BYTES)
    future_time = time.time() + 3600
    os.utime(old_jpg, (future_time, future_time))

    moved_dir = tmp_path / "Ada_moved"
    real_scandir = os.scandir
    rename_refused = False

    @contextmanager
    def attempt_rename_during_cleanup(
        path: str | os.PathLike[str],
    ) -> Iterator[Iterator[os.DirEntry[str]]]:
        nonlocal rename_refused
        with real_scandir(path) as listing:
            yield listing
        if not rename_refused and Path(os.fsdecode(path)) == person_dir:
            try:
                person_dir.rename(moved_dir)
            except PermissionError:
                rename_refused = True

    with patch(
        "wgsextract_cli.core.person_photo.os.scandir",
        side_effect=attempt_rename_during_cleanup,
    ):
        saved = _write_person_photo_windows(
            person_dir, PNG_BYTES, "image/png", "person_photo.png", None
        )

    assert rename_refused
    assert not moved_dir.exists()
    assert saved.rel_path == "person_photo.png"
    assert not old_jpg.exists()


def _mock_windows_pin_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    build: int = 16299,
    open_folders: object | None = None,
    open_file: object | None = None,
    close_handles: object | None = None,
) -> SimpleNamespace:
    close_mock = Mock() if close_handles is None else close_handles
    fake_native = SimpleNamespace(
        on_local_drive=lambda _path: True,
        open_folders=open_folders or Mock(return_value=[10, 20]),
        open_file=open_file or Mock(),
        close_handles=close_mock,
    )
    fake_sys = SimpleNamespace(
        platform="win32",
        getwindowsversion=lambda: SimpleNamespace(build=build),
    )
    monkeypatch.setattr(win_photo, "sys", fake_sys)
    monkeypatch.setattr(win_photo, "windows_no_reparse", fake_native, raising=False)
    return fake_native


def test_2654_windows_photo_pinned_revalidates_after_open_and_closes_handles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    person_dir = tmp_path / "Ada"
    person_dir.mkdir()
    moved_dir = tmp_path / "Ada_moved"

    def swap_then_return_handles(path: Path) -> list[int]:
        assert path == Path(os.path.realpath(person_dir))
        person_dir.rename(moved_dir)
        person_dir.mkdir()
        return [10, 20]

    fake_native = _mock_windows_pin_env(
        monkeypatch, open_folders=swap_then_return_handles
    )

    with pytest.raises(PermissionError, match="folder changed"):
        _write_person_photo_windows(
            person_dir, PNG_BYTES, "image/png", "person_photo.png", None
        )

    fake_native.close_handles.assert_called_once_with([10, 20])
    assert list(person_dir.iterdir()) == []


def test_2654_windows_photo_pinned_upload_creates_temp_via_folder_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    person_dir = tmp_path / "Ada"
    person_dir.mkdir()
    opened_via_handle: list[tuple[int, str, int, int]] = []
    real_open = os.open

    def fake_open_file(handle: int, name: str, flags: int, mode: int = 0o666) -> int:
        opened_via_handle.append((handle, name, flags, mode))
        return real_open(person_dir / name, flags, mode)

    fake_native = _mock_windows_pin_env(monkeypatch, open_file=fake_open_file)

    saved = _write_person_photo_windows(
        person_dir, PNG_BYTES, "image/png", "person_photo.png", None
    )

    assert saved.rel_path == "person_photo.png"
    assert len(opened_via_handle) == 1
    assert opened_via_handle[0][0] == 20
    assert opened_via_handle[0][1].startswith(".person_photo.")
    assert (person_dir / "person_photo.png").read_bytes() == PNG_BYTES
    fake_native.close_handles.assert_called_once_with([10, 20])


@pytest.mark.parametrize("build", [16298, 16299], ids=["before-1709", "1709"])
def test_2654_windows_photo_einval_falls_back_only_before_windows_1709(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    build: int,
) -> None:
    person_dir = tmp_path / "Ada"
    person_dir.mkdir()
    (person_dir / "person_photo.png").write_bytes(PNG_BYTES)
    einval = OSError(errno.EINVAL, "OBJ_DONT_REPARSE unsupported")
    _mock_windows_pin_env(
        monkeypatch, build=build, open_folders=Mock(side_effect=einval)
    )

    with caplog.at_level(logging.WARNING, logger="wgsextract_cli.core.person_photo"):
        detected = _detect_person_photo_windows(person_dir, ("ada",), None)

    if build == 16298:
        assert detected is not None
        assert detected.rel_path == "person_photo.png"
        assert any(
            "Windows 10 version 1709" in record.getMessage()
            for record in caplog.records
        )
        saved = _write_person_photo_windows(
            person_dir, JPEG_BYTES, "image/jpeg", "person_photo.jpg", None
        )
        assert saved.rel_path == "person_photo.jpg"
    else:
        assert detected is None
        with pytest.raises(PermissionError, match="not accessible or not allowed"):
            _write_person_photo_windows(
                person_dir, JPEG_BYTES, "image/jpeg", "person_photo.jpg", None
            )


def test_2654_windows_photo_non_einval_fails_closed_even_before_windows_1709(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    person_dir = tmp_path / "Ada"
    person_dir.mkdir()
    (person_dir / "person_photo.png").write_bytes(PNG_BYTES)
    eloop = OSError(errno.ELOOP, "junction encountered")
    _mock_windows_pin_env(
        monkeypatch, build=16298, open_folders=Mock(side_effect=eloop)
    )

    assert _detect_person_photo_windows(person_dir, ("ada",), None) is None
    with pytest.raises(PermissionError, match="not accessible or not allowed"):
        _write_person_photo_windows(
            person_dir, JPEG_BYTES, "image/jpeg", "person_photo.jpg", None
        )


def test_2654_windows_photo_unpinned_upload_refuses_swap_before_writing_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    person_dir = tmp_path / "Ada"
    person_dir.mkdir()
    moved_dir = tmp_path / "Ada_moved"
    if sys.platform == "win32":
        monkeypatch.setattr(
            win_photo.windows_no_reparse, "on_local_drive", lambda _path: False
        )
    real_open = os.open
    swapped = False

    def swap_on_temp_open(
        path: object, flags: int, mode: int = 0o777, **kwargs: object
    ) -> int:
        nonlocal swapped
        # Swap before opening the temp file because Windows refuses to rename
        # a directory once a handle inside it is open (WinError 5).
        if not swapped and ".tmp" in str(path):
            swapped = True
            person_dir.rename(moved_dir)
            person_dir.mkdir()
        return real_open(path, flags, mode, **kwargs)  # type: ignore[arg-type]

    with (
        patch.object(os, "open", swap_on_temp_open),
        pytest.raises(PermissionError, match="folder changed"),
    ):
        _write_person_photo_windows(
            person_dir, PNG_BYTES, "image/png", "person_photo.png", None
        )

    assert swapped
    assert list(moved_dir.iterdir()) == []
    assert not (person_dir / "person_photo.png").exists()
    # Temp file opened after the swap stayed empty because write was aborted.
    temp_files = list(person_dir.glob(".person_photo.*.tmp"))
    assert len(temp_files) == 1
    assert temp_files[0].read_bytes() == b""


def test_2654_windows_photo_unpinned_detect_refuses_folder_swap_during_sniff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    person_dir = tmp_path / "Ada"
    person_dir.mkdir()
    (person_dir / "person_photo.png").write_bytes(PNG_BYTES)
    moved_dir = tmp_path / "Ada_moved"
    if sys.platform == "win32":
        monkeypatch.setattr(
            win_photo.windows_no_reparse, "on_local_drive", lambda _path: False
        )
    real_open = os.open
    swapped = False

    def swap_on_candidate_open(
        path: object, flags: int, mode: int = 0o777, **kwargs: object
    ) -> int:
        nonlocal swapped
        if not swapped and Path(str(path)) == person_dir / "person_photo.png":
            swapped = True
            person_dir.rename(moved_dir)
            person_dir.mkdir()
            (person_dir / "person_photo.png").write_bytes(PNG_BYTES)
        return real_open(path, flags, mode, **kwargs)  # type: ignore[arg-type]

    with patch.object(os, "open", swap_on_candidate_open):
        assert _detect_person_photo_windows(person_dir, ("ada",), None) is None
    assert swapped

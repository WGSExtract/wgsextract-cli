"""Tests for non-fatal upload cleanup and post-cleanup detection verification."""

from __future__ import annotations

import http.client
import json
import logging
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest

from tests.server_helpers import TOKEN, Client, _serve
from tests.server_helpers import work as work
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

    with (
        caplog.at_level(logging.WARNING, logger="wgsextract_cli.core.person_photo"),
        patch(
            "wgsextract_cli.core.person_photo.os.scandir",
            side_effect=swap_folder_after_scandir,
        ),
        pytest.raises(PermissionError, match=r"older photo file could not be removed"),
    ):
        _write_person_photo_windows(
            person_dir, PNG_BYTES, "image/png", "person_photo.png", None
        )

    assert swapped
    assert any("folder changed" in record.getMessage() for record in caplog.records)

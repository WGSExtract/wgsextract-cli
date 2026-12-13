"""Tests for person photo detection, magic-byte sniffing, HTTP endpoints, and CLI."""

from __future__ import annotations

import http.client
import io
import json
import logging
import os
import stat
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest

from tests.server_helpers import TOKEN, Client, _serve
from tests.server_helpers import work as work
from wgsextract_cli.core import _person_photo_windows as win_photo
from wgsextract_cli.core._person_photo_common import is_linked
from wgsextract_cli.core.folder_scope import FolderScope
from wgsextract_cli.core.person_photo import (
    MAX_PHOTO_BYTES,
    PhotoChangedError,
    _detect_person_photo_windows,
    _has_reparse_ancestor,
    _open_person_photo_windows,
    _write_person_photo_windows,
    detect_person_photo,
    open_person_photo,
    remove_person_photo,
    sniff_image_type,
    write_person_photo,
)
from wgsextract_cli.main import main
from wgsextract_cli.server import library_photo as library_photo_mod
from wgsextract_cli.server import library_registry as library_registry_mod
from wgsextract_cli.server.library_registry import LibraryRegistry
from wgsextract_cli.server.operations import PathGuard

# Minimal valid image headers/payloads for each supported format.
JPEG_BYTES = (
    b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
)
PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)
WEBP_BYTES = b"RIFF\x14\x00\x00\x00WEBPVP8 \x08\x00\x00\x00\x00\x00\x00\x00"
GIF89_BYTES = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
GIF87_BYTES = b"GIF87a\x01\x00\x01\x00\x00\x00\x00;"
AVIF_BYTES = b"\x00\x00\x00\x18ftypavif\x00\x00\x00\x00mif1avif"
AVIF_MIF1_BYTES = b"\x00\x00\x00\x18ftypmif1\x00\x00\x00\x00miafavif"
HEIC_BYTES = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic"
HEIC_MIF1_BYTES = b"\x00\x00\x00\x18ftypmif1\x00\x00\x00\x00heicmiaf"
HEIF_BYTES = b"\x00\x00\x00\x14ftypmif1\x00\x00\x00\x00miaf"
MP4_BYTES = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isommp41"
SVG_BYTES = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'


def _raw_http(
    client: Client,
    method: str,
    path: str,
    *,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
    token: str | None = TOKEN,
) -> tuple[int, dict[str, str], bytes]:
    url = urlsplit(client.url)
    conn = http.client.HTTPConnection(url.hostname or "127.0.0.1", url.port, timeout=15)
    req_headers: dict[str, str] = {}
    if token is not None:
        req_headers["Authorization"] = f"Bearer {token}"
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


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (JPEG_BYTES, "image/jpeg"),
        (PNG_BYTES, "image/png"),
        (WEBP_BYTES, "image/webp"),
        (GIF89_BYTES, "image/gif"),
        (GIF87_BYTES, "image/gif"),
        (AVIF_BYTES, "image/avif"),
        (AVIF_MIF1_BYTES, "image/avif"),
        (HEIC_BYTES, "image/heic"),
        (HEIC_MIF1_BYTES, "image/heic"),
        (HEIF_BYTES, "image/heif"),
        (SVG_BYTES, None),
        (MP4_BYTES, None),
        (b"<html><body>hi</body></html>", None),
        (b"plain text file", None),
        (b"", None),
    ],
)
def test_2191_sniff_image_type_accepts_raster_images_and_rejects_svg_and_non_images(
    payload: bytes, expected: str | None
) -> None:
    assert sniff_image_type(payload) == expected


def test_2191_detection_precedence_and_name_normalization(tmp_path: Path) -> None:
    person_dir = tmp_path / "Ken_McDonald"
    person_dir.mkdir()
    # Subfolder image must never be picked up.
    sub = person_dir / "photos"
    sub.mkdir()
    (sub / "person_photo.png").write_bytes(PNG_BYTES)
    assert detect_person_photo(person_dir, person_name="Ken McDonald") is None

    # Tier 3 precedence: avatar > person > photo > profile > picture.
    (person_dir / "picture.jpg").write_bytes(JPEG_BYTES)
    assert (
        detect_person_photo(person_dir, person_name="Ken McDonald").rel_path
        == "picture.jpg"
    )  # type: ignore[union-attr]
    (person_dir / "profile.png").write_bytes(PNG_BYTES)
    assert (
        detect_person_photo(person_dir, person_name="Ken McDonald").rel_path
        == "profile.png"
    )  # type: ignore[union-attr]
    (person_dir / "photo.webp").write_bytes(WEBP_BYTES)
    assert (
        detect_person_photo(person_dir, person_name="Ken McDonald").rel_path
        == "photo.webp"
    )  # type: ignore[union-attr]
    (person_dir / "person.gif").write_bytes(GIF89_BYTES)
    assert (
        detect_person_photo(person_dir, person_name="Ken McDonald").rel_path
        == "person.gif"
    )  # type: ignore[union-attr]
    (person_dir / "avatar.avif").write_bytes(AVIF_BYTES)
    detected = detect_person_photo(person_dir, person_name="Ken McDonald")
    assert detected is not None
    assert detected.rel_path == "avatar.avif"
    assert detected.media_type == "image/avif"
    assert detected.removable is False

    # Tier 2: person/folder name (case-insensitive, space/-/_ equivalent) beats tier 3.
    (person_dir / "ken-mcdonald.JPG").write_bytes(JPEG_BYTES)
    detected = detect_person_photo(person_dir, person_name="Ken McDonald")
    assert detected is not None
    assert detected.rel_path == "ken-mcdonald.JPG"
    assert detected.media_type == "image/jpeg"
    assert detected.removable is False

    # Tier 1: person_photo.* beats everything.
    (person_dir / "person_photo.png").write_bytes(PNG_BYTES)
    detected = detect_person_photo(person_dir, person_name="Ken McDonald")
    assert detected is not None
    assert detected.rel_path == "person_photo.png"
    assert detected.media_type == "image/png"
    assert detected.removable is True


def test_2191_detection_skips_renamed_non_images_svg_and_oversized_files(
    tmp_path: Path,
) -> None:
    person_dir = tmp_path / "Byron"
    person_dir.mkdir()
    # Fake SVG renamed as person_photo.jpg must be ignored.
    (person_dir / "person_photo.jpg").write_bytes(SVG_BYTES)
    (person_dir / "avatar.svg").write_bytes(SVG_BYTES)
    # Oversized file named Byron.png must be ignored.
    oversized = person_dir / "Byron.png"
    with oversized.open("wb") as stream:
        stream.write(PNG_BYTES)
        stream.truncate(MAX_PHOTO_BYTES + 1)
    # Valid fallback should still be picked.
    (person_dir / "photo.webp").write_bytes(WEBP_BYTES)

    detected = detect_person_photo(person_dir, person_name="Byron")
    assert detected is not None
    assert detected.rel_path == "photo.webp"
    assert detected.media_type == "image/webp"


def test_2191_detection_and_storage_reject_symlinks(tmp_path: Path) -> None:
    outside = tmp_path / "secret.png"
    outside.write_bytes(PNG_BYTES)
    person_dir = tmp_path / "Ada"
    person_dir.mkdir()
    link = person_dir / "person_photo.png"
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")

    # Symlink must be ignored by detection.
    assert detect_person_photo(person_dir, person_name="Ada") is None
    # Removing photo must not remove the symlink or its target.
    assert remove_person_photo(person_dir) is False
    assert link.is_symlink() and outside.exists()
    # Writing over a symlink must be refused.
    with pytest.raises(PermissionError):
        write_person_photo(person_dir, PNG_BYTES)
    assert outside.read_bytes() == PNG_BYTES


def test_2191_server_library_photo_serve_upload_replace_remove_and_validators(
    client: Client, work: Path
) -> None:
    person_dir = work / "Byron"
    person_dir.mkdir()
    (person_dir / "sample.bam").write_bytes(b"fixture")
    # Put PNG bytes under a .jpg name to verify Content-Type comes from sniffing.
    (person_dir / "byron.jpg").write_bytes(PNG_BYTES)

    status, library = client.request("GET", "/library")
    assert status == 200
    [person] = library["people"]
    assert person["avatar"]["path"] == "byron.jpg"
    assert person["avatar"]["media_type"] == "image/png"
    assert person["avatar"]["removable"] is False
    assert isinstance(person["avatar"]["mtime"], int)
    person_id = person["id"]

    # Read endpoint serves sniffed type, nosniff, cache validators, and exact Content-Length.
    code, headers, body = _raw_http(client, "GET", f"/library/people/{person_id}/photo")
    assert code == 200
    assert headers["content-type"] == "image/png"
    assert headers["content-length"] == str(len(PNG_BYTES))
    assert headers["x-content-type-options"] == "nosniff"
    assert "etag" in headers and "last-modified" in headers
    assert body == PNG_BYTES

    # Conditional GET/HEAD returns 304 without Content-Length (never Content-Length: 0).
    for method in ("GET", "HEAD"):
        for validator in (
            {"If-None-Match": headers["etag"]},
            {"If-Modified-Since": headers["last-modified"]},
        ):
            code, headers304, body304 = _raw_http(
                client,
                method,
                f"/library/people/{person_id}/photo?v={person['avatar']['mtime']}",
                headers=validator,
            )
            assert code == 304
            assert body304 == b""
            assert "content-length" not in headers304
            assert headers304["etag"] == headers["etag"]
            assert headers304["last-modified"] == headers["last-modified"]
            assert headers304["x-content-type-options"] == "nosniff"

    # Keep-alive HTTP/1.1 connection stays cleanly framed across a bodyless 304 and a 200.
    parsed = urlsplit(client.url)
    conn = http.client.HTTPConnection(
        parsed.hostname or "127.0.0.1", parsed.port, timeout=15
    )
    try:
        conn.request(
            "GET",
            f"/v1/library/people/{person_id}/photo",
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "If-None-Match": headers["etag"],
            },
        )
        resp304 = conn.getresponse()
        assert resp304.status == 304
        assert resp304.read() == b""
        assert resp304.getheader("Content-Length") is None
        conn.request(
            "GET",
            f"/v1/library/people/{person_id}/photo",
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        resp200 = conn.getresponse()
        assert resp200.status == 200
        assert resp200.read() == PNG_BYTES
    finally:
        conn.close()

    # HEAD works without returning a body and reports the representation Content-Length.
    code, head_headers, head_body = _raw_http(
        client, "HEAD", f"/library/people/{person_id}/photo"
    )
    assert code == 200
    assert head_headers["content-type"] == "image/png"
    assert head_headers["content-length"] == str(len(PNG_BYTES))
    assert head_body == b""

    # Reject SVG and non-image uploads.
    code, _, _ = _raw_http(
        client,
        "POST",
        f"/library/people/{person_id}/photo",
        body=SVG_BYTES,
        headers={"Content-Type": "image/jpeg"},
    )
    assert code == 415
    code, _, _ = _raw_http(
        client,
        "POST",
        f"/library/people/{person_id}/photo",
        body=b"not an image",
        headers={"Content-Type": "application/octet-stream"},
    )
    assert code == 415
    # Reject SVG content-type header immediately.
    code, _, _ = _raw_http(
        client,
        "POST",
        f"/library/people/{person_id}/photo",
        body=PNG_BYTES,
        headers={"Content-Type": "image/svg+xml"},
    )
    assert code == 415
    # Reject oversized Content-Length (> 20 MiB).
    code, _, _ = _raw_http(
        client,
        "POST",
        f"/library/people/{person_id}/photo",
        body=b"",
        headers={
            "Content-Type": "image/jpeg",
            "Content-Length": str(MAX_PHOTO_BYTES + 1),
        },
    )
    assert code == 413

    # Upload JPEG -> creates person_photo.jpg, leaves byron.jpg intact.
    code, _, body = _raw_http(
        client,
        "POST",
        f"/library/people/{person_id}/photo",
        body=JPEG_BYTES,
        headers={"Content-Type": "image/jpeg"},
    )
    assert code == 200
    uploaded = json.loads(body)["avatar"]
    assert uploaded["path"] == "person_photo.jpg"
    assert uploaded["media_type"] == "image/jpeg"
    assert uploaded["removable"] is True
    assert (person_dir / "person_photo.jpg").read_bytes() == JPEG_BYTES
    assert (person_dir / "byron.jpg").exists()

    # Replace with WebP -> writes person_photo.webp and deletes person_photo.jpg.
    code, _, body = _raw_http(
        client,
        "POST",
        f"/library/people/{person_id}/photo",
        body=WEBP_BYTES,
        headers={"Content-Type": "application/octet-stream"},
    )
    assert code == 200
    replaced = json.loads(body)["avatar"]
    assert replaced["path"] == "person_photo.webp"
    assert replaced["media_type"] == "image/webp"
    assert (person_dir / "person_photo.webp").read_bytes() == WEBP_BYTES
    assert not (person_dir / "person_photo.jpg").exists()
    assert (person_dir / "byron.jpg").exists()

    # Remove deletes ONLY person_photo.*, falling back to byron.jpg.
    code, _, body = _raw_http(client, "DELETE", f"/library/people/{person_id}/photo")
    assert code == 200
    removed = json.loads(body)
    assert removed["removed"] is True
    assert removed["avatar"]["path"] == "byron.jpg"
    assert removed["avatar"]["removable"] is False
    assert not (person_dir / "person_photo.webp").exists()
    assert (person_dir / "byron.jpg").exists()

    # Path traversal in person id is refused (404).
    code, _, _ = _raw_http(client, "GET", "/library/people/..%2F..%2Fetc/photo")
    assert code == 404

    # Missing bearer token is refused (401).
    code, _, _ = _raw_http(
        client, "GET", f"/library/people/{person_id}/photo", token=None
    )
    assert code == 401

    # Symlink placed inside person folder cannot be read or overwritten.
    outside = work.parent / "outside.png"
    outside.write_bytes(PNG_BYTES)
    link = person_dir / "person_photo.png"
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError):
        pass
    else:
        code, _, body = _raw_http(client, "GET", f"/library/people/{person_id}/photo")
        assert code == 200
        assert body == PNG_BYTES  # served from byron.jpg, NOT the symlink
        code, _, _ = _raw_http(
            client,
            "POST",
            f"/library/people/{person_id}/photo",
            body=PNG_BYTES,
            headers={"Content-Type": "image/png"},
        )
        assert code == 403
        assert link.is_symlink() and outside.read_bytes() == PNG_BYTES


def test_2191_mygenomes_show_lists_detected_photo(tmp_path: Path) -> None:
    library = tmp_path / "library"
    lab = tmp_path / "lab"
    lab.mkdir()
    (lab / "AB12345.bam").write_bytes(b"\0" * 128)

    def run_cli(*argv: str) -> tuple[int, str]:
        out = io.StringIO()
        code = 0
        with redirect_stdout(out), patch.object(sys, "argv", ["wgsextract", *argv]):
            try:
                main()
            except SystemExit as exc:
                code = int(exc.code or 0)
        return code, out.getvalue()

    code, raw = run_cli(
        "--json",
        "mygenomes",
        "add",
        str(lab),
        "--name",
        "Byron",
        "--mygenomes-library",
        str(library),
    )
    assert code == 0, raw
    entry_id = json.loads(raw)["details"]["changed"][0]["id"]
    entry_folder = library / entry_id

    # Initially no photo.
    code, raw = run_cli(
        "--json", "mygenomes", "show", entry_id, "--mygenomes-library", str(library)
    )
    assert code == 0
    assert json.loads(raw)["details"]["photo"] is None

    # Add Byron.png in the entry root -> detected by mygenomes show (JSON + human).
    (entry_folder / "Byron.png").write_bytes(PNG_BYTES)
    code, raw = run_cli(
        "--json", "mygenomes", "show", entry_id, "--mygenomes-library", str(library)
    )
    assert code == 0
    photo = json.loads(raw)["details"]["photo"]
    assert photo["path"] == "Byron.png"
    assert photo["media_type"] == "image/png"
    assert isinstance(photo["mtime"], int)

    code, text = run_cli(
        "mygenomes", "show", entry_id, "--mygenomes-library", str(library)
    )
    assert code == 0
    assert "Photo: Byron.png (image/png)" in text


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX dir_fd pinning test")
def test_2191_posix_parent_symlink_swap_cannot_redirect_upload_or_delete(
    tmp_path: Path,
) -> None:
    from wgsextract_cli.core import person_photo

    assert getattr(person_photo, "_SUPPORTS_POSIX_DIR_FD", False) is True
    allowed_root = tmp_path / "allowed"
    parent = allowed_root / "family"
    person_dir = parent / "Ada"
    person_dir.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside_ada = outside / "Ada"
    outside_ada.mkdir(parents=True)
    outside_photo = outside_ada / "person_photo.jpg"
    outside_photo.write_bytes(JPEG_BYTES)
    scope = FolderScope([allowed_root])

    # 1. Swap parent to a symlink right before dir_fd open -> refused before any write.
    real_open = os.open
    swapped_before_open = False

    def swap_before_dir_open(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        flags: int,
        *args: object,
        **kwargs: object,
    ) -> int:
        nonlocal swapped_before_open
        if (
            not swapped_before_open
            and not kwargs.get("dir_fd")
            and Path(os.fsdecode(path)) == person_dir
        ):
            swapped_before_open = True
            moved = allowed_root / "family_real"
            parent.rename(moved)
            os.symlink(outside, parent)
        return real_open(path, flags, *args, **kwargs)  # type: ignore[arg-type]

    with (
        patch(
            "wgsextract_cli.core.person_photo.os.open", side_effect=swap_before_dir_open
        ),
        pytest.raises(PermissionError),
    ):
        write_person_photo(person_dir, PNG_BYTES, allowed=scope.allows)

    assert swapped_before_open
    assert not (outside_ada / "person_photo.png").exists()
    assert outside_photo.read_bytes() == JPEG_BYTES

    # Restore real layout for post-pinning tests.
    parent.unlink()
    (allowed_root / "family_real").rename(parent)

    # 2. Swap parent AFTER dir_fd is pinned (right before os.replace) -> write stays
    # strictly in the original pinned directory and never touches outside.
    real_replace = os.replace
    swapped_before_replace = False

    def swap_before_replace(
        src: object,
        dst: object,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        nonlocal swapped_before_replace
        if not swapped_before_replace:
            swapped_before_replace = True
            parent.rename(allowed_root / "family_moved_upload")
            os.symlink(outside, parent)
        real_replace(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)  # type: ignore[arg-type]

    with patch(
        "wgsextract_cli.core.person_photo.os.replace", side_effect=swap_before_replace
    ):
        saved = write_person_photo(person_dir, PNG_BYTES, allowed=scope.allows)

    assert swapped_before_replace
    assert saved.rel_path == "person_photo.png"
    assert not (outside_ada / "person_photo.png").exists()
    assert outside_photo.read_bytes() == JPEG_BYTES
    assert (
        allowed_root / "family_moved_upload" / "Ada" / "person_photo.png"
    ).read_bytes() == PNG_BYTES

    # Restore layout, then test DELETE when parent is swapped right before os.unlink.
    parent.unlink()
    (allowed_root / "family_moved_upload").rename(parent)
    real_unlink = os.unlink
    swapped_before_unlink = False

    def swap_before_unlink(path: object, *, dir_fd: int | None = None) -> None:
        nonlocal swapped_before_unlink
        if not swapped_before_unlink:
            swapped_before_unlink = True
            parent.rename(allowed_root / "family_moved_delete")
            os.symlink(outside, parent)
        real_unlink(path, dir_fd=dir_fd)  # type: ignore[arg-type]

    with patch(
        "wgsextract_cli.core.person_photo.os.unlink", side_effect=swap_before_unlink
    ):
        removed = remove_person_photo(person_dir, allowed=scope.allows)

    assert swapped_before_unlink
    assert removed is True
    assert outside_photo.read_bytes() == JPEG_BYTES
    assert not (
        allowed_root / "family_moved_delete" / "Ada" / "person_photo.png"
    ).exists()


def test_2191_concurrent_uploads_of_different_formats_and_removals_stay_consistent(
    tmp_path: Path,
) -> None:
    person_dir = tmp_path / "Ada"
    person_dir.mkdir()
    errors: list[BaseException] = []
    barrier = threading.Barrier(3)

    def worker(payload: bytes | None, rounds: int) -> None:
        try:
            barrier.wait(timeout=5)
            for _ in range(rounds):
                if payload is None:
                    remove_person_photo(person_dir)
                else:
                    saved = write_person_photo(person_dir, payload)
                    assert saved.size_bytes == len(payload)
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(JPEG_BYTES, 15)),
        threading.Thread(target=worker, args=(PNG_BYTES, 15)),
        threading.Thread(target=worker, args=(None, 10)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)

    assert not errors
    remaining = [
        p.name for p in person_dir.iterdir() if p.name.startswith("person_photo.")
    ]
    assert len(remaining) <= 1


def test_2191_upload_cleanup_failure_is_non_fatal_and_newest_upload_wins(
    client: Client, work: Path, caplog: pytest.LogCaptureFixture
) -> None:
    person_dir = work / "Ada"
    person_dir.mkdir()
    (person_dir / "sample.bam").write_bytes(b"fixture")
    old_jpg = person_dir / "person_photo.jpg"
    old_jpg.write_bytes(JPEG_BYTES)
    old_time = time.time() - 60
    os.utime(old_jpg, (old_time, old_time))

    status, library = client.request("GET", "/library")
    assert status == 200
    person_id = library["people"][0]["id"]

    # PermissionError when cleaning up older person_photo.jpg is non-fatal (returns 200),
    # logs the leftover, and detection prefers the newer person_photo.png over older .jpg.
    real_unlink = os.unlink

    def fail_unlink_jpg(path: object, *args: object, **kwargs: object) -> None:
        if str(path).endswith("person_photo.jpg"):
            raise PermissionError("cannot delete old photo")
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
    assert code == 200
    assert json.loads(body)["avatar"]["path"] == "person_photo.png"
    assert any("person_photo.jpg" in record.getMessage() for record in caplog.records)
    assert old_jpg.exists()
    assert (person_dir / "person_photo.png").read_bytes() == PNG_BYTES

    # Detection and serving must return the newer person_photo.png, not the stale .jpg.
    detected = detect_person_photo(person_dir, person_name="Ada")
    assert detected is not None
    assert detected.rel_path == "person_photo.png"
    win_detected = _detect_person_photo_windows(person_dir, ("ada",), None)
    assert win_detected is not None
    assert win_detected.rel_path == "person_photo.png"
    code, headers, served = _raw_http(
        client, "GET", f"/library/people/{person_id}/photo"
    )
    assert code == 200
    assert headers["content-type"] == "image/png"
    assert served == PNG_BYTES

    # FileNotFoundError during cleanup IS ignored so concurrent disappearance succeeds.
    def missing_unlink_jpg(path: object, *args: object, **kwargs: object) -> None:
        if str(path).endswith("person_photo.jpg"):
            raise FileNotFoundError("already gone")
        real_unlink(path, *args, **kwargs)  # type: ignore[arg-type]

    with patch(
        "wgsextract_cli.core.person_photo.os.unlink", side_effect=missing_unlink_jpg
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

    # PermissionError / OSError on DELETE must propagate to 403 / 500, not return 200.
    def fail_delete_perm(path: object, *args: object, **kwargs: object) -> None:
        if str(path).endswith("person_photo.png"):
            raise PermissionError("read-only folder")
        real_unlink(path, *args, **kwargs)  # type: ignore[arg-type]

    with patch(
        "wgsextract_cli.core.person_photo.os.unlink", side_effect=fail_delete_perm
    ):
        code, _, _ = _raw_http(client, "DELETE", f"/library/people/{person_id}/photo")
    assert code == 403

    def fail_delete_io(path: object, *args: object, **kwargs: object) -> None:
        if str(path).endswith("person_photo.png"):
            raise OSError("disk I/O error")
        real_unlink(path, *args, **kwargs)  # type: ignore[arg-type]

    with patch(
        "wgsextract_cli.core.person_photo.os.unlink", side_effect=fail_delete_io
    ):
        code, _, _ = _raw_http(client, "DELETE", f"/library/people/{person_id}/photo")
    assert code == 500

    # FileNotFoundError during DELETE is ignored cleanly.
    def missing_delete(path: object, *args: object, **kwargs: object) -> None:
        raise FileNotFoundError("already removed")

    with patch(
        "wgsextract_cli.core.person_photo.os.unlink", side_effect=missing_delete
    ):
        code, _, body = _raw_http(
            client, "DELETE", f"/library/people/{person_id}/photo"
        )
    assert code == 200
    assert json.loads(body)["removed"] is False


def test_2191_photo_endpoints_reuse_snapshot_person_folder_index_with_invalidation(
    client: Client, work: Path, tmp_path: Path
) -> None:
    for name, payload in (
        ("Ada", PNG_BYTES),
        ("Grace", JPEG_BYTES),
        ("Linus", WEBP_BYTES),
    ):
        folder = work / name
        folder.mkdir()
        (folder / f"{name.lower()}.bam").write_bytes(b"fixture")
        (folder / "avatar.png").write_bytes(payload)

    from wgsextract_cli.server.library import scan_library as real_scan

    scan_calls = 0

    def counting_scan(*args: object, **kwargs: object) -> object:
        nonlocal scan_calls
        scan_calls += 1
        return real_scan(*args, **kwargs)  # type: ignore[arg-type]

    with patch.object(library_registry_mod, "scan_library", side_effect=counting_scan):
        status, library = client.request("GET", "/library")
        assert status == 200
        assert scan_calls == 1
        people = {person["name"]: person["id"] for person in library["people"]}
        assert set(people) == {"Ada", "Grace", "Linus"}

        # Serving GET and HEAD for all people reuses the snapshot index (0 extra scans).
        for person_id in people.values():
            code, _, body = _raw_http(
                client, "GET", f"/library/people/{person_id}/photo"
            )
            assert code == 200 and body
            code, _, _ = _raw_http(client, "HEAD", f"/library/people/{person_id}/photo")
            assert code == 200
        assert scan_calls == 1

        # Deleting a person's folder invalidates the index and yields 404.
        linus_dir = work / "Linus"
        for child in linus_dir.iterdir():
            child.unlink()
        linus_dir.rmdir()
        code, _, _ = _raw_http(
            client, "GET", f"/library/people/{people['Linus']}/photo"
        )
        assert code == 404
        assert scan_calls == 2

    # Different guard scopes never share a cached person-folder index.
    other_root = tmp_path / "other_root"
    other_root.mkdir()
    reg = LibraryRegistry(tmp_path / "registry.json")
    try:
        guard_a = PathGuard([work])
        guard_b = PathGuard([other_root])
        assert reg.resolve_person_folder(people["Ada"], guard_a) is not None
        assert reg.resolve_person_folder(people["Ada"], guard_b) is None
    finally:
        reg.close()


def test_2191_read_side_symlink_and_file_swaps_after_detection_are_rejected(
    client: Client, work: Path
) -> None:
    ada_dir = work / "Ada"
    grace_dir = work / "Grace"
    ada_dir.mkdir()
    grace_dir.mkdir()
    (ada_dir / "ada.bam").write_bytes(b"fixture")
    (grace_dir / "grace.bam").write_bytes(b"fixture")
    ada_photo = ada_dir / "Ada.png"
    grace_photo = grace_dir / "Grace.jpg"
    ada_photo.write_bytes(PNG_BYTES)
    grace_photo.write_bytes(JPEG_BYTES)

    status, library = client.request("GET", "/library")
    assert status == 200
    people = {person["name"]: person["id"] for person in library["people"]}
    ada_id = people["Ada"]

    def run_with_swap(method: str, swap_fn: object) -> tuple[int, bytes]:
        swapped = False

        def intercepted_open(
            folder: Path, detected: object, *, allowed: object = None
        ) -> object:
            nonlocal swapped
            if not swapped:
                swapped = True
                swap_fn()  # type: ignore[operator]
            return open_person_photo(folder, detected, allowed=allowed)  # type: ignore[arg-type]

        with patch.object(
            library_photo_mod, "open_person_photo", side_effect=intercepted_open
        ):
            code, _, body = _raw_http(client, method, f"/library/people/{ada_id}/photo")
        assert swapped
        return code, body

    # 1. Swap detected photo for a symlink to another person's image inside the allowed root.
    symlink_probe = work / ".symlink_probe"
    try:
        os.symlink(grace_photo, symlink_probe)
        symlink_probe.unlink()
        symlinks_supported = True
    except (OSError, NotImplementedError):
        symlinks_supported = False

    if symlinks_supported:
        for method in ("GET", "HEAD"):
            ada_photo.unlink(missing_ok=True)
            ada_photo.write_bytes(PNG_BYTES)

            def swap_to_grace_symlink() -> None:
                ada_photo.unlink()
                os.symlink(grace_photo, ada_photo)

            code, body = run_with_swap(method, swap_to_grace_symlink)
            assert code == 409
            assert JPEG_BYTES not in body

    # 2. Swap detected photo for a different regular file (inode/size/content mismatch).
    ada_photo.unlink(missing_ok=True)
    ada_photo.write_bytes(PNG_BYTES)

    def swap_to_other_regular() -> None:
        replacement = ada_dir / ".replacement.tmp"
        replacement.write_bytes(WEBP_BYTES)
        os.replace(replacement, ada_photo)

    code, body = run_with_swap("GET", swap_to_other_regular)
    assert code == 409
    assert WEBP_BYTES not in body

    # 3. Delete detected photo between detection and open -> 404.
    ada_photo.unlink(missing_ok=True)
    ada_photo.write_bytes(PNG_BYTES)
    code, _ = run_with_swap("GET", lambda: ada_photo.unlink())
    assert code == 404


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX dir_fd pinning test")
def test_2191_detect_person_photo_rejects_swapped_parent_symlink(
    tmp_path: Path,
) -> None:
    allowed_root = tmp_path / "allowed"
    parent = allowed_root / "family"
    person_dir = parent / "Ada"
    person_dir.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside_ada = outside / "Ada"
    outside_ada.mkdir(parents=True)
    (outside_ada / "Ada.png").write_bytes(PNG_BYTES)

    real_open = os.open
    swapped = False

    def swap_before_dir_open(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        flags: int,
        *args: object,
        **kwargs: object,
    ) -> int:
        nonlocal swapped
        if (
            not swapped
            and not kwargs.get("dir_fd")
            and Path(os.fsdecode(path)) == person_dir
        ):
            swapped = True
            parent.rename(allowed_root / "family_real")
            os.symlink(outside, parent)
        return real_open(path, flags, *args, **kwargs)  # type: ignore[arg-type]

    # Call with allowed=None so only _verify_pinned_dir_fd can reject the swap.
    with patch(
        "wgsextract_cli.core.person_photo.os.open", side_effect=swap_before_dir_open
    ):
        assert detect_person_photo(person_dir, person_name="Ada", allowed=None) is None
    assert swapped


def test_2191_windows_open_person_photo_verifies_identity_and_refuses_swaps(
    tmp_path: Path,
) -> None:
    root = tmp_path / "library"
    ada_dir = root / "Ada"
    grace_dir = root / "Grace"
    ada_dir.mkdir(parents=True)
    grace_dir.mkdir(parents=True)
    ada_photo = ada_dir / "Ada.png"
    grace_photo = grace_dir / "Grace.jpg"
    ada_photo.write_bytes(PNG_BYTES)
    grace_photo.write_bytes(JPEG_BYTES)
    scope = FolderScope([root])

    detected = detect_person_photo(ada_dir, person_name="Ada", allowed=scope.allows)
    assert detected is not None

    # Intact file opens and matches detected identity.
    with _open_person_photo_windows(ada_dir, detected, scope.allows) as (file, info):
        assert file.read() == PNG_BYTES
        assert info.st_dev == detected.dev
        assert info.st_ino == detected.ino

    # Replacing with a symlink to another person's photo is refused.
    try:
        ada_photo.unlink()
        os.symlink(grace_photo, ada_photo)
    except (OSError, NotImplementedError):
        pass
    else:
        with (
            pytest.raises(PhotoChangedError),
            _open_person_photo_windows(ada_dir, detected, scope.allows),
        ):
            pass

    # Replacing with a different regular file fails identity check.
    ada_photo.unlink(missing_ok=True)
    replacement = ada_dir / ".swap.tmp"
    replacement.write_bytes(WEBP_BYTES)
    os.replace(replacement, ada_photo)
    with (
        pytest.raises(PhotoChangedError),
        _open_person_photo_windows(ada_dir, detected, scope.allows),
    ):
        pass

    # Missing file raises FileNotFoundError.
    ada_photo.unlink()
    with (
        pytest.raises(FileNotFoundError),
        _open_person_photo_windows(ada_dir, detected, scope.allows),
    ):
        pass


def test_2191_removing_person_evicts_folder_index_entry(
    tmp_path: Path, work: Path
) -> None:
    ada_dir = work / "Ada"
    ada_dir.mkdir()
    (ada_dir / "ada.bam").write_bytes(b"fixture")
    (ada_dir / "Ada.png").write_bytes(PNG_BYTES)

    reg = LibraryRegistry(tmp_path / "registry.json")
    guard = PathGuard([work])
    try:
        library = reg.snapshot(
            guard, guard, include_unlisted=True, results=lambda _: ()
        )
        ada_id = library["people"][0]["id"]
        assert reg._folder_index is not None
        assert ada_id in reg._folder_index.entries

        reg.edit_person(ada_id, library["version"], {"removed": True}, guard, guard)
        assert reg._folder_index is not None
        assert ada_id not in reg._folder_index.entries
    finally:
        reg.close()


def test_2191_serve_photo_permission_error_does_not_leak_path(
    client: Client, work: Path
) -> None:
    ada_dir = work / "Ada"
    ada_dir.mkdir()
    (ada_dir / "ada.bam").write_bytes(b"fixture")
    (ada_dir / "Ada.png").write_bytes(PNG_BYTES)

    status, library = client.request("GET", "/library")
    assert status == 200
    ada_id = library["people"][0]["id"]

    secret_path = r"C:\Users\Alice\Private\Ada\Ada.png"
    with patch.object(
        library_photo_mod,
        "open_person_photo",
        side_effect=PermissionError(13, "Permission denied", secret_path),
    ):
        code, _, body = _raw_http(client, "GET", f"/library/people/{ada_id}/photo")

    assert code == 403
    payload = json.loads(body)
    assert payload["error"]["code"] == "path_not_allowed"
    assert payload["error"]["message"] == "Person photo is not accessible."
    assert "Alice" not in body.decode("utf-8")
    assert "Ada.png" not in body.decode("utf-8")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file mode test")
def test_2191_write_person_photo_uses_umask_and_preserves_existing_mode(
    tmp_path: Path,
) -> None:
    person_dir = tmp_path / "Ada"
    person_dir.mkdir()
    probe = person_dir / ".umask_probe"
    probe.write_bytes(b"x")
    expected_new_mode = stat.S_IMODE(probe.stat().st_mode)
    probe.unlink()

    saved = write_person_photo(person_dir, PNG_BYTES)
    target = person_dir / saved.rel_path
    assert stat.S_IMODE(target.stat().st_mode) == expected_new_mode

    for preserved in (0o640, 0o664):
        os.chmod(target, preserved)
        write_person_photo(person_dir, PNG_BYTES)
        assert stat.S_IMODE(target.stat().st_mode) == preserved


def test_2191_windows_reparse_check_allows_cloud_placeholders_and_blocks_links(
    tmp_path: Path,
) -> None:
    root = tmp_path / "OneDrive"
    ada_dir = root / "Ada"
    ada_dir.mkdir(parents=True)
    photo = ada_dir / "Ada.png"
    photo.write_bytes(PNG_BYTES)
    real_dir_stat = ada_dir.lstat()

    def fake_stat(
        base: os.stat_result, *, attrs: int = 0, tag: int = 0
    ) -> SimpleNamespace:
        return SimpleNamespace(
            st_mode=base.st_mode,
            st_ino=base.st_ino,
            st_dev=base.st_dev,
            st_nlink=base.st_nlink,
            st_uid=base.st_uid,
            st_gid=base.st_gid,
            st_size=base.st_size,
            st_atime=base.st_atime,
            st_mtime=base.st_mtime,
            st_ctime=base.st_ctime,
            st_atime_ns=base.st_atime_ns,
            st_mtime_ns=base.st_mtime_ns,
            st_ctime_ns=base.st_ctime_ns,
            st_file_attributes=attrs,
            st_reparse_tag=tag,
        )

    reparse = stat.FILE_ATTRIBUTE_REPARSE_POINT
    # Cloud-sync placeholders (e.g. OneDrive IO_REPARSE_TAG_CLOUD) are not links.
    assert is_linked(fake_stat(real_dir_stat, attrs=reparse, tag=0x9000001A)) is False  # type: ignore[arg-type]
    assert is_linked(fake_stat(real_dir_stat, attrs=reparse, tag=0x80000021)) is False  # type: ignore[arg-type]
    # Name-surrogate tags (symlinks, junctions, global reparse) and zero tags are refused.
    assert is_linked(fake_stat(real_dir_stat, attrs=reparse, tag=0xA000000C)) is True  # type: ignore[arg-type]
    assert is_linked(fake_stat(real_dir_stat, attrs=reparse, tag=0xA0000003)) is True  # type: ignore[arg-type]
    assert is_linked(fake_stat(real_dir_stat, attrs=reparse, tag=0xA0000019)) is True  # type: ignore[arg-type]
    assert is_linked(fake_stat(real_dir_stat, attrs=reparse, tag=0)) is True  # type: ignore[arg-type]

    real_lstat = Path.lstat

    def patched_lstat(tag: int) -> object:
        def _lstat(self: Path) -> object:
            base = real_lstat(self)
            if self == root:
                return fake_stat(base, attrs=reparse, tag=tag)
            return base

        return _lstat

    with patch.object(Path, "lstat", patched_lstat(0x9000001A)):
        assert _has_reparse_ancestor(ada_dir) is False
        detected = _detect_person_photo_windows(ada_dir, ("ada",), None)
        assert detected is not None and detected.rel_path == "Ada.png"

    for link_tag in (0xA000000C, 0xA0000003, 0xA0000019):
        with patch.object(Path, "lstat", patched_lstat(link_tag)):
            assert _has_reparse_ancestor(ada_dir) is True
            assert _detect_person_photo_windows(ada_dir, ("ada",), None) is None


def test_2191_windows_write_readonly_target_cleans_up_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    person_dir = tmp_path / "Ada"
    person_dir.mkdir()
    existing = person_dir / "person_photo.png"
    existing.write_bytes(PNG_BYTES)
    os.chmod(existing, 0o444)

    native_win32 = sys.platform == "win32"
    monkeypatch.setattr(sys, "platform", "win32")
    real_open = os.open
    real_unlink = Path.unlink
    open_modes: list[int] = []
    tmp_writable_at_replace: list[bool] = []
    make_tmp_readonly = False

    def spy_open(path: object, flags: int, mode: int = 0o777) -> int:
        if isinstance(path, Path) and path.name.startswith(".person_photo."):
            open_modes.append(mode)
        return real_open(path, flags, mode)  # type: ignore[arg-type]

    def win_unlink(self: Path, missing_ok: bool = False) -> None:
        try:
            info = self.lstat()
        except FileNotFoundError:
            if missing_ok:
                return
            raise
        if not (info.st_mode & stat.S_IWRITE):
            raise PermissionError("Cannot unlink read-only file on Windows")
        real_unlink(self, missing_ok=missing_ok)

    def failing_replace(src: Path, dst: Path) -> None:
        tmp_writable_at_replace.append(bool(src.lstat().st_mode & stat.S_IWRITE))
        if make_tmp_readonly:
            os.chmod(src, 0o444)
        raise PermissionError("Target is read-only on Windows")

    try:
        with ExitStack() as stack:
            stack.enter_context(patch.object(os, "open", spy_open))
            if native_win32 and sys.platform == "win32":
                real_open_file = win_photo.windows_no_reparse.open_file

                def spy_open_file(
                    folder: int, name: str, flags: int, mode: int = 0o666
                ) -> int:
                    if name.startswith(".person_photo."):
                        open_modes.append(mode)
                    return real_open_file(folder, name, flags, mode)

                stack.enter_context(
                    patch.object(
                        win_photo.windows_no_reparse, "open_file", spy_open_file
                    )
                )
            stack.enter_context(patch.object(os, "replace", failing_replace))
            stack.enter_context(patch.object(Path, "unlink", win_unlink))
            with pytest.raises(PermissionError):
                _write_person_photo_windows(
                    person_dir, PNG_BYTES, "image/png", "person_photo.png", None
                )
            assert open_modes == [0o666]
            assert tmp_writable_at_replace == [True]
            assert [p.name for p in person_dir.iterdir()] == ["person_photo.png"]

            make_tmp_readonly = True
            with pytest.raises(PermissionError):
                _write_person_photo_windows(
                    person_dir, PNG_BYTES, "image/png", "person_photo.png", None
                )
            assert [p.name for p in person_dir.iterdir()] == ["person_photo.png"]
    finally:
        os.chmod(existing, 0o644)


def test_2673_rewriting_invalid_header_photo_in_place_invalidates_warm_snapshot(
    tmp_path: Path,
) -> None:
    from wgsextract_cli.server.library import stat_ctime_reliable

    root = tmp_path / "lib"
    alice = root / "Alice"
    bob = root / "Bob"
    alice.mkdir(parents=True)
    bob.mkdir(parents=True)
    (tmp_path / "state").mkdir()

    vcf_body = "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
    alice_vcf = alice / "alice.vcf"
    alice_vcf.write_text(vcf_body, encoding="utf-8")
    alice_photo = alice / "person_photo.jpg"
    alice_photo.write_bytes(b"not a valid jpeg header")

    bob_vcf = bob / "bob.vcf"
    bob_vcf.write_text(vcf_body, encoding="utf-8")
    bob_fallback = bob / "avatar.png"
    bob_fallback.write_bytes(PNG_BYTES)
    bob_photo = bob / "person_photo.jpg"
    bob_photo.write_bytes(b"corrupt higher-priority header")

    old_ns = time.time_ns() - 5_000_000_000
    for item in (
        alice_vcf,
        alice_photo,
        alice,
        bob_vcf,
        bob_fallback,
        bob_photo,
        bob,
        root,
    ):
        os.utime(item, ns=(old_ns, old_ns))

    guard = PathGuard([root])
    reg = LibraryRegistry(tmp_path / "state" / "library.json")
    try:
        snap1 = reg.snapshot(guard, guard, include_unlisted=False, results=lambda _: ())
        by_name1 = {p["name"]: p for p in snap1["people"]}
        assert "avatar" not in by_name1["Alice"]
        assert by_name1["Bob"]["avatar"]["path"] == "avatar.png"
        if stat_ctime_reliable():
            assert False in reg._snapshot_cache

        # Rewrite Alice's invalid-header photo in place without changing folder listing.
        alice_photo.write_bytes(JPEG_BYTES)
        os.utime(alice, ns=(old_ns, old_ns))

        snap2 = reg.snapshot(guard, guard, include_unlisted=False, results=lambda _: ())
        by_name2 = {p["name"]: p for p in snap2["people"]}
        assert by_name2["Alice"]["avatar"]["path"] == "person_photo.jpg"
        assert by_name2["Alice"]["avatar"]["media_type"] == "image/jpeg"
        assert by_name2["Bob"]["avatar"]["path"] == "avatar.png"
        if stat_ctime_reliable():
            assert False in reg._snapshot_cache

        # Rewrite Bob's higher-priority invalid candidate in place to supersede avatar.png.
        bob_photo.write_bytes(JPEG_BYTES)
        os.utime(bob, ns=(old_ns, old_ns))

        snap3 = reg.snapshot(guard, guard, include_unlisted=False, results=lambda _: ())
        by_name3 = {p["name"]: p for p in snap3["people"]}
        assert by_name3["Bob"]["avatar"]["path"] == "person_photo.jpg"
        assert by_name3["Bob"]["avatar"]["media_type"] == "image/jpeg"
    finally:
        reg.close()

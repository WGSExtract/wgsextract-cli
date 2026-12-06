"""Tests for person photo detection, magic-byte sniffing, HTTP endpoints, and CLI."""

from __future__ import annotations

import http.client
import io
import json
import os
import sys
from collections.abc import Iterator
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest

from tests.server_helpers import TOKEN, Client, _serve
from tests.server_helpers import work as work
from wgsextract_cli.core.person_photo import (
    MAX_PHOTO_BYTES,
    detect_person_photo,
    remove_person_photo,
    sniff_image_type,
    write_person_photo,
)
from wgsextract_cli.main import main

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

    # Read endpoint serves sniffed type, nosniff, cache validators.
    code, headers, body = _raw_http(client, "GET", f"/library/people/{person_id}/photo")
    assert code == 200
    assert headers["content-type"] == "image/png"
    assert headers["x-content-type-options"] == "nosniff"
    assert "etag" in headers and "last-modified" in headers
    assert body == PNG_BYTES

    # Conditional GET returns 304.
    code, headers304, body304 = _raw_http(
        client,
        "GET",
        f"/library/people/{person_id}/photo?v={person['avatar']['mtime']}",
        headers={"If-None-Match": headers["etag"]},
    )
    assert code == 304
    assert body304 == b""
    assert headers304["x-content-type-options"] == "nosniff"

    # HEAD works without returning a body.
    code, head_headers, head_body = _raw_http(
        client, "HEAD", f"/library/people/{person_id}/photo"
    )
    assert code == 200
    assert head_headers["content-type"] == "image/png"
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

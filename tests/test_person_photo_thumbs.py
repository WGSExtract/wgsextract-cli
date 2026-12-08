"""Tests for person photo thumbnails, state-dir cache, and shared edit guards."""

from __future__ import annotations

import http.client
import io
import json
import os
import stat
import struct
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest

from tests.server_helpers import TOKEN, Client, _serve
from tests.server_helpers import work as work
from wgsextract_cli.core import photo_thumbnails as thumbs_mod
from wgsextract_cli.core.config import get_config_path
from wgsextract_cli.core.paths import is_reparse_link
from wgsextract_cli.core.person_photo import is_linked as photo_is_linked
from wgsextract_cli.core.person_photo import sniff_image_type
from wgsextract_cli.core.photo_thumbnails import (
    MAX_DECODE_PIXELS,
    generate_thumbnail,
    has_thumbnail_encoder,
    invalidate_person_thumbnails,
    thumbnail_cache_dir,
    write_cached_thumbnail,
)
from wgsextract_cli.server import library_http as library_http_mod
from wgsextract_cli.server import library_photo as library_photo_mod
from wgsextract_cli.server.http_api import Server
from wgsextract_cli.server.jobs import JobManager
from wgsextract_cli.server.library import is_linked as library_is_linked
from wgsextract_cli.server.library_registry import LibraryRegistry
from wgsextract_cli.server.operations import PathGuard, RequestError

# Pillow is optional at runtime and only reaches the dev environment via multiqc.
Image = pytest.importorskip("PIL.Image")
ImageOps = pytest.importorskip("PIL.ImageOps")


def _make_jpeg(
    width: int,
    height: int,
    color: tuple[int, int, int] = (40, 120, 200),
    *,
    orientation: int | None = None,
) -> bytes:
    img = Image.new("RGB", (width, height), color)
    buf = io.BytesIO()
    if orientation is not None:
        exif = img.getexif()
        exif[274] = orientation  # Orientation tag
        img.save(buf, format="JPEG", quality=95, exif=exif)
    else:
        img.save(buf, format="JPEG", quality=95)
    return buf.getvalue()


def _make_rgba_png(
    width: int,
    height: int,
    color: tuple[int, int, int, int] = (30, 160, 90, 180),
) -> bytes:
    img = Image.new("RGBA", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _color_key_png(mode: str, key: int | tuple[int, int, int]) -> bytes:
    """Return a 300x200 PNG whose left half is the transparent color ``key``."""
    img = Image.new(mode, (300, 200), key)
    img.paste((0, 0, 255) if mode == "RGB" else 200, (150, 0, 300, 200))
    buf = io.BytesIO()
    img.save(buf, format="PNG", transparency=key)
    return buf.getvalue()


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


def _setup_person(
    client: Client, work: Path, filename: str, data: bytes
) -> tuple[Path, str]:
    person_dir = work / "Ada"
    person_dir.mkdir(exist_ok=True)
    (person_dir / "ada.bam").write_bytes(b"fixture")
    (person_dir / filename).write_bytes(data)
    status, library = client.request("GET", "/library")
    assert status == 200
    return person_dir, library["people"][0]["id"]


@pytest.fixture
def client(tmp_path: Path, work: Path) -> Iterator[Client]:
    with _serve(tmp_path, [work], browse_roots=[work]) as http:
        yield http


def test_2218_thumbnails_respect_size_bounds_aspect_alpha_and_exif(
    client: Client, work: Path
) -> None:
    # Wide 600x400 JPEG with EXIF orientation 6 (90 deg CW -> 400x600 upright).
    large_jpeg = _make_jpeg(600, 400, (10, 90, 180), orientation=6)
    person_dir, ada_id = _setup_person(client, work, "Ada.jpg", large_jpeg)

    for size in (64, 256):
        code, headers, body = _raw_http(
            client, "GET", f"/library/people/{ada_id}/photo?size={size}&v=1"
        )
        assert code == 200
        assert headers["content-type"] == "image/jpeg"
        assert headers["x-content-type-options"] == "nosniff"
        assert headers["cache-control"] == "private, no-cache"
        assert headers["etag"].endswith(f'-t{size}"')
        with Image.open(io.BytesIO(body)) as thumb:
            assert max(thumb.size) == size
            # Orientation 6 transposes 600x400 to portrait (height > width).
            assert thumb.height == size
            assert thumb.width < thumb.height
            assert not thumb.getexif()

    # Alpha PNG preserves transparency as PNG and never upscales small inputs.
    small_png = _make_rgba_png(32, 20)
    (person_dir / "Ada.jpg").unlink()
    (person_dir / "Ada.png").write_bytes(small_png)
    code, headers, body = _raw_http(
        client, "GET", f"/library/people/{ada_id}/photo?size=64"
    )
    assert code == 200
    assert headers["content-type"] == "image/png"
    with Image.open(io.BytesIO(body)) as thumb:
        assert thumb.size == (32, 20)
        assert thumb.mode == "RGBA"

    # Invalid thumbnail sizes and extra query params are rejected with 400.
    for bad_query in ("size=128", "size=0", "size=full", "size=64&size=256", "foo=1"):
        code, _, payload = _raw_http(
            client, "GET", f"/library/people/{ada_id}/photo?{bad_query}"
        )
        assert code == 400
        assert json.loads(payload)["error"]["code"] == "usage"


def test_2218_thumbnail_cache_hit_head_304_and_invalidation_on_change(
    tmp_path: Path, work: Path
) -> None:
    first_jpeg = _make_jpeg(512, 384, (20, 100, 190))
    second_jpeg = _make_jpeg(400, 400, (200, 50, 40))

    with _serve(tmp_path, [work], browse_roots=[work]) as client:
        person_dir, ada_id = _setup_person(client, work, "Ada.jpg", first_jpeg)
        cache_dir = thumbnail_cache_dir(tmp_path / "state") / ada_id

        gen_calls = 0
        real_gen = thumbs_mod.generate_thumbnail

        def counting_gen(raw: bytes, size: int) -> object:
            nonlocal gen_calls
            gen_calls += 1
            return real_gen(raw, size)

        with patch.object(library_photo_mod, "generate_thumbnail", counting_gen):
            # First GET generates and caches the 64 px thumbnail.
            code1, headers1, body1 = _raw_http(
                client, "GET", f"/library/people/{ada_id}/photo?size=64"
            )
            assert code1 == 200
            assert gen_calls == 1
            cached_files = sorted(p.name for p in cache_dir.iterdir())
            assert len(cached_files) == 1
            assert cached_files[0].endswith("-64.jpg")

            # Second GET is a disk cache hit: generate_thumbnail is not called again.
            code2, headers2, body2 = _raw_http(
                client, "GET", f"/library/people/{ada_id}/photo?size=64"
            )
            assert code2 == 200
            assert gen_calls == 1
            assert body2 == body1
            assert headers2["etag"] == headers1["etag"]

            # HEAD and conditional GET with If-None-Match reuse the cached thumbnail.
            head_code, head_headers, head_body = _raw_http(
                client, "HEAD", f"/library/people/{ada_id}/photo?size=64"
            )
            assert head_code == 200
            assert head_body == b""
            assert head_headers["content-length"] == str(len(body1))
            assert head_headers["etag"] == headers1["etag"]
            assert gen_calls == 1

            not_mod, nm_headers, nm_body = _raw_http(
                client,
                "GET",
                f"/library/people/{ada_id}/photo?size=64",
                headers={"If-None-Match": headers1["etag"]},
            )
            assert not_mod == 304
            assert nm_body == b""
            assert nm_headers["etag"] == headers1["etag"]
            assert gen_calls == 1

            # Replacing the photo on disk invalidates the cache by etag and prunes the old file.
            tmp_photo = person_dir / ".replace.tmp"
            tmp_photo.write_bytes(second_jpeg)
            os.replace(tmp_photo, person_dir / "Ada.jpg")

            code3, headers3, body3 = _raw_http(
                client, "GET", f"/library/people/{ada_id}/photo?size=64"
            )
            assert code3 == 200
            assert gen_calls == 2
            assert headers3["etag"] != headers1["etag"]
            assert body3 != body1
            with Image.open(io.BytesIO(body3)) as thumb:
                assert thumb.size == (64, 64)
            new_cached = sorted(p.name for p in cache_dir.iterdir())
            assert len(new_cached) == 1
            assert new_cached != cached_files

        # Uploading a new photo immediately clears cached thumbnails for that person.
        upload_code, _, _ = _raw_http(
            client,
            "POST",
            f"/library/people/{ada_id}/photo",
            body=first_jpeg,
            headers={"Content-Type": "image/jpeg"},
        )
        assert upload_code == 200
        assert not cache_dir.exists() or list(cache_dir.iterdir()) == []

        # Populate again, then verify DELETE clears cached thumbnails too.
        code4, _, _ = _raw_http(
            client, "GET", f"/library/people/{ada_id}/photo?size=256"
        )
        assert code4 == 200
        assert len(list(cache_dir.iterdir())) == 1
        del_code, _, _ = _raw_http(client, "DELETE", f"/library/people/{ada_id}/photo")
        assert del_code == 200
        assert not cache_dir.exists() or list(cache_dir.iterdir()) == []


def test_2218_thumbnail_falls_back_to_original_when_encoder_unavailable_or_oversized(
    tmp_path: Path, work: Path
) -> None:
    jpeg = _make_jpeg(300, 200, (90, 40, 150))
    with _serve(tmp_path, [work], browse_roots=[work]) as client:
        _, ada_id = _setup_person(client, work, "Ada.jpg", jpeg)

        with patch.object(library_photo_mod, "has_thumbnail_encoder", lambda: False):
            code, headers, body = _raw_http(
                client, "GET", f"/library/people/{ada_id}/photo?size=64"
            )
        assert code == 200
        assert body == jpeg
        assert not headers["etag"].endswith('-t64"')
        assert not (thumbnail_cache_dir(tmp_path / "state") / ada_id).exists()

    # Excessive pixel count fails closed to None without decoding full pixels.
    with patch.object(thumbs_mod, "MAX_DECODE_PIXELS", 100):
        assert generate_thumbnail(jpeg, 64) is None
    assert MAX_DECODE_PIXELS >= 1_000_000


@contextmanager
def _serve_remote(
    state_dir: Path, work: Path, *, host: str = "genomes.example"
) -> Iterator[Client]:
    manager = JobManager(state_dir / "jobs", config_path=get_config_path())
    server = Server(
        0,
        TOKEN,
        manager,
        PathGuard([work]),
        browse_guard=PathGuard([work]),
        listen="0.0.0.0",
        allowed_hosts=frozenset({host}),
        public_url=f"https://{host}",
    )
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    try:
        yield Client(f"http://127.0.0.1:{server.server_port}")
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
        manager.shutdown()


def test_2218_thumbnail_access_rules_match_photo_route(
    tmp_path: Path, work: Path
) -> None:
    jpeg = _make_jpeg(320, 240, (60, 140, 80))
    with _serve(tmp_path, [work], browse_roots=[work]) as client:
        person_dir, ada_id = _setup_person(client, work, "Ada.jpg", jpeg)

        # Unauthenticated thumbnail request is rejected with 401.
        code, _, _ = _raw_http(
            client, "GET", f"/library/people/{ada_id}/photo?size=64", token=None
        )
        assert code == 401

        # Warm the thumbnail cache.
        code, _, _ = _raw_http(client, "GET", f"/library/people/{ada_id}/photo?size=64")
        assert code == 200
        cache_dir = thumbnail_cache_dir(tmp_path / "state") / ada_id
        assert len(list(cache_dir.iterdir())) == 1

        # Deleting the photo on disk returns 404 even though a cached thumbnail exists.
        (person_dir / "Ada.jpg").unlink()
        code, _, _ = _raw_http(client, "GET", f"/library/people/{ada_id}/photo?size=64")
        assert code == 404

        # Restore photo, warm cache, then remove the person -> 404 and cache cleared.
        (person_dir / "Ada.jpg").write_bytes(jpeg)
        assert (
            _raw_http(client, "GET", f"/library/people/{ada_id}/photo?size=64")[0]
            == 200
        )
        status, library = client.request("GET", "/library")
        assert status == 200
        rm_status, _ = client.request(
            "POST",
            f"/library/people/{ada_id}/remove",
            {"version": library["version"], "confirmed": True},
        )
        assert rm_status == 200
        assert (
            _raw_http(client, "GET", f"/library/people/{ada_id}/photo?size=64")[0]
            == 404
        )
        assert not cache_dir.exists() or list(cache_dir.iterdir()) == []

    # Non-loopback (remote/read-only) server serves thumbnails on GET/HEAD, refuses edits.
    remote_dir = tmp_path / "remote_state"
    remote_dir.mkdir()
    remote_host = "genomes.example"
    with _serve_remote(remote_dir, work, host=remote_host) as remote_client:
        ada_dir = work / "Ada"
        (ada_dir / "Ada.jpg").write_bytes(jpeg)
        lib_code, _, lib_body = _raw_http(
            remote_client, "GET", "/library", headers={"Host": remote_host}
        )
        assert lib_code == 200
        ada_id = json.loads(lib_body)["people"][0]["id"]

        for method in ("GET", "HEAD"):
            code, headers, _ = _raw_http(
                remote_client,
                method,
                f"/library/people/{ada_id}/photo?size=64",
                headers={"Host": remote_host},
            )
            assert code == 200
            assert headers["etag"].endswith('-t64"')

        post_code, _, post_body = _raw_http(
            remote_client,
            "POST",
            f"/library/people/{ada_id}/photo",
            body=jpeg,
            headers={"Content-Type": "image/jpeg", "Host": remote_host},
        )
        assert post_code == 403
        assert json.loads(post_body)["error"]["code"] == "library_read_only"

        lib_post_code, _, lib_post_body = _raw_http(
            remote_client,
            "POST",
            "/library/people",
            body=json.dumps({"version": "0" * 64, "name": "Grace"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Host": remote_host},
        )
        assert lib_post_code == 403
        assert json.loads(lib_post_body)["error"]["code"] == "library_read_only"


def test_2218_shared_local_edit_guard_and_public_helpers_preserve_behaviour(
    tmp_path: Path, work: Path
) -> None:
    jpeg = _make_jpeg(100, 100)

    # 1. State directory inside genome folder refuses both photo edits and library edits.
    state_inside_work = work / ".state"
    state_inside_work.mkdir()
    with _serve(state_inside_work, [work], browse_roots=[work]) as inside_client:
        _, ada_id = _setup_person(inside_client, work, "Ada.jpg", jpeg)

        # Thumbnails are still served, but never cached inside the genome folders.
        thumb_code, thumb_headers, _ = _raw_http(
            inside_client, "GET", f"/library/people/{ada_id}/photo?size=64"
        )
        assert thumb_code == 200
        assert thumb_headers["etag"].endswith('-t64"')
        assert not thumbnail_cache_dir(state_inside_work / "state").exists()

        photo_code, _, photo_body = _raw_http(
            inside_client,
            "POST",
            f"/library/people/{ada_id}/photo",
            body=jpeg,
            headers={"Content-Type": "image/jpeg"},
        )
        assert photo_code == 403
        photo_err = json.loads(photo_body)["error"]
        assert photo_err["code"] == "library_read_only"
        assert photo_err["message"] == (
            "Photo edits need state outside the genome folders."
        )

        lib_code, _, lib_body = _raw_http(
            inside_client,
            "POST",
            "/library/people",
            body=json.dumps({"version": "0" * 64, "name": "Grace"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        assert lib_code == 403
        lib_err = json.loads(lib_body)["error"]
        assert lib_err["code"] == "library_read_only"
        assert lib_err["message"] == (
            "Library edits need state outside the genome folders."
        )

    # 2. Query parameters on mutation routes preserve exact messages.
    with _serve(tmp_path, [work], browse_roots=[work]) as local_client:
        _, ada_id = _setup_person(local_client, work, "Ada.jpg", jpeg)

        photo_code, _, photo_body = _raw_http(
            local_client,
            "DELETE",
            f"/library/people/{ada_id}/photo?extra=1",
        )
        assert photo_code == 400
        assert json.loads(photo_body)["error"] == {
            "code": "usage",
            "message": "Photo edits do not accept query parameters.",
        }

        lib_code, _, lib_body = _raw_http(
            local_client,
            "POST",
            "/library/people?extra=1",
            body=b"{}",
            headers={"Content-Type": "application/json"},
        )
        assert lib_code == 400
        assert json.loads(lib_body)["error"] == {
            "code": "usage",
            "message": "Library edits accept a JSON body, not a query.",
        }

    # 3. Missing server token refuses both photo edits and library edits with 401.
    fake_http = SimpleNamespace(
        server=SimpleNamespace(
            loopback=True,
            token="",
        )
    )
    with pytest.raises(RequestError) as photo_exc:
        library_photo_mod._check_mutation_access(fake_http, {})  # type: ignore[arg-type]
    assert photo_exc.value.status == 401
    assert photo_exc.value.code == "unauthorized"
    assert str(photo_exc.value) == "Photo edits require a server token."

    with pytest.raises(RequestError) as lib_exc:
        library_http_mod._read_mutation(fake_http, {})  # type: ignore[arg-type]
    assert lib_exc.value.status == 401
    assert lib_exc.value.code == "unauthorized"
    assert str(lib_exc.value) == "Library edits require a server token."

    # 4. Public is_linked helpers delegate to core.paths.is_reparse_link consistently.
    real_stat = tmp_path.lstat()
    reparse = stat.FILE_ATTRIBUTE_REPARSE_POINT
    for attrs, tag in (
        (0, 0),
        (reparse, 0x9000001A),
        (reparse, 0xA000000C),
        (reparse, 0),
    ):
        fake = SimpleNamespace(
            st_mode=real_stat.st_mode,
            st_file_attributes=attrs,
            st_reparse_tag=tag,
        )
        expected = is_reparse_link(fake)  # type: ignore[arg-type]
        assert library_is_linked(fake) is expected  # type: ignore[arg-type]
        assert photo_is_linked(fake) is expected  # type: ignore[arg-type]

    # 5. Public LibraryRegistry.read_registry() reads persisted state cleanly.
    reg = LibraryRegistry(tmp_path / "public_read_registry.json")
    try:
        assert reg.read_registry().people == {}
    finally:
        reg.close()


def test_2218_thumbnail_applies_exif_orientation_to_the_downscaled_image() -> None:
    # Left half red, right half blue; orientation 6 displays it rotated 90 deg CW,
    # so the red half must end up on top.
    img = Image.new("RGB", (600, 400), (220, 20, 20))
    img.paste((20, 20, 220), (300, 0, 600, 400))
    exif = img.getexif()
    exif[274] = 6
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=95, exif=exif)

    transposed_sizes: list[tuple[int, int]] = []
    real_transpose = ImageOps.exif_transpose

    def recording_transpose(image: object, **kwargs: object) -> object:
        transposed_sizes.append(image.size)  # type: ignore[attr-defined]
        return real_transpose(image, **kwargs)

    with patch.object(ImageOps, "exif_transpose", recording_transpose):
        thumb = generate_thumbnail(buf.getvalue(), 64)

    assert thumb is not None
    # Orientation runs on the small image, never on a full-size copy.
    assert transposed_sizes and max(transposed_sizes[0]) <= 64
    with Image.open(io.BytesIO(thumb.data)) as out:
        assert out.size == (43, 64)
        top = out.getpixel((21, 8))
        bottom = out.getpixel((21, 56))
    assert top[0] > 150 and top[2] < 100
    assert bottom[2] > 150 and bottom[0] < 100


@pytest.mark.parametrize(
    ("mode", "key", "opaque"),
    [("RGB", (255, 0, 0), (0, 0, 255, 255)), ("L", 7, (200, 200, 200, 255))],
)
def test_2218_thumbnail_keeps_color_key_transparency(
    mode: str, key: int | tuple[int, int, int], opaque: tuple[int, ...]
) -> None:
    thumb = generate_thumbnail(_color_key_png(mode, key), 64)

    assert thumb is not None
    assert thumb.media_type == "image/png"
    with Image.open(io.BytesIO(thumb.data)) as out:
        assert out.mode == "RGBA"
        assert out.size == (64, 43)
        assert out.getpixel((5, 20))[3] == 0
        assert out.getpixel((60, 20)) == opaque


def test_2218_thumbnail_decodes_only_with_the_sniffed_format_plugin() -> None:
    # A TGA image whose header also sniffs as HEIC: TGA has no magic bytes, so
    # Pillow would decode it unless the plugin is pinned to the sniffed type.
    width = height = 4
    disguised = (
        b"\x00\x00\x02\x00ftypheic"
        + struct.pack("<HHBB", width, height, 24, 0x20)
        + b"\x10\x20\x30" * (width * height)
    )
    assert sniff_image_type(disguised) == "image/heic"
    with Image.open(io.BytesIO(disguised)) as unrestricted:
        assert unrestricted.format == "TGA"

    assert generate_thumbnail(disguised, 64) is None


def test_2218_thumbnail_decodes_at_most_two_images_at_once() -> None:
    png = _make_rgba_png(80, 80)
    real_open = Image.open
    lock = threading.Lock()
    gate = threading.Event()
    active = 0
    peak = 0

    def gated_open(*args: object, **kwargs: object) -> object:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            gate.wait(timeout=10)
            return real_open(*args, **kwargs)
        finally:
            with lock:
                active -= 1

    results: list[object] = []
    with patch.object(Image, "open", gated_open):
        workers = [
            threading.Thread(target=lambda: results.append(generate_thumbnail(png, 64)))
            for _ in range(4)
        ]
        for worker in workers:
            worker.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with lock:
                if active >= 2:
                    break
            time.sleep(0.01)
        time.sleep(0.1)
        with lock:
            assert active == 2
        gate.set()
        for worker in workers:
            worker.join(timeout=10)

    assert peak == 2
    assert len(results) == 4
    assert all(result is not None for result in results)


def test_2218_thumbnail_decode_failures_are_remembered_per_photo_version(
    tmp_path: Path, work: Path
) -> None:
    # Sniffs as JPEG but has no decodable image data.
    broken = b"\xff\xd8\xff\xe0" + b"\x00" * 64
    with _serve(tmp_path, [work], browse_roots=[work]) as client:
        person_dir, ada_id = _setup_person(client, work, "Ada.jpg", broken)

        calls = 0
        real_gen = thumbs_mod.generate_thumbnail

        def counting_gen(raw: bytes, size: int) -> object:
            nonlocal calls
            calls += 1
            return real_gen(raw, size)

        with patch.object(library_photo_mod, "generate_thumbnail", counting_gen):
            for size in (64, 256, 64):
                code, headers, body = _raw_http(
                    client, "GET", f"/library/people/{ada_id}/photo?size={size}"
                )
                assert code == 200
                assert body == broken
                assert not headers["etag"].endswith(f'-t{size}"')
            assert calls == 1

            # A new photo version is decoded again.
            replacement = person_dir / ".replace.tmp"
            replacement.write_bytes(_make_jpeg(100, 80))
            os.replace(replacement, person_dir / "Ada.jpg")
            code, headers, _ = _raw_http(
                client, "GET", f"/library/people/{ada_id}/photo?size=64"
            )
            assert code == 200
            assert headers["etag"].endswith('-t64"')
            assert calls == 2


def test_2218_thumbnail_encoder_probe_is_cached() -> None:
    has_thumbnail_encoder.cache_clear()
    try:
        with patch.dict(sys.modules, {"PIL": None}):
            assert has_thumbnail_encoder() is False
        # The failed import is not retried on later requests.
        assert has_thumbnail_encoder() is False
    finally:
        has_thumbnail_encoder.cache_clear()
    assert has_thumbnail_encoder() is True


def test_2218_thumbnail_cache_prunes_temp_files_left_by_failed_writes(
    tmp_path: Path,
) -> None:
    cache_root = thumbnail_cache_dir(tmp_path)
    person_id = "a" * 32
    person_dir = cache_root / person_id
    person_dir.mkdir(parents=True)
    abandoned = person_dir / f".thumb.{'1' * 16}.tmp"
    in_progress = person_dir / f".thumb.{'2' * 16}.tmp"
    unrelated = person_dir / "notes.tmp"
    for path in (abandoned, in_progress, unrelated):
        path.write_bytes(b"partial")
    hour_ago = time.time() - 3600
    os.utime(abandoned, (hour_ago, hour_ago))

    thumb = generate_thumbnail(_make_jpeg(100, 80), 64)
    assert thumb is not None
    write_cached_thumbnail(cache_root, person_id, "b" * 32, 64, thumb)

    assert sorted(p.name for p in person_dir.iterdir()) == sorted(
        [f"{'b' * 32}-64.jpg", in_progress.name, unrelated.name]
    )

    # Invalidation removes every cached thumbnail and temp file for the person.
    invalidate_person_thumbnails(cache_root, person_id)
    assert sorted(p.name for p in person_dir.iterdir()) == [unrelated.name]


@pytest.mark.skipif(
    os.open not in os.supports_dir_fd, reason="needs folder-relative opens"
)
def test_2364_thumbnail_write_stays_in_the_folder_it_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_root = thumbnail_cache_dir(tmp_path / "state")
    person_id = "a" * 32
    (cache_root / person_id).mkdir(parents=True)
    outside = tmp_path / "outside"
    (outside / person_id).mkdir(parents=True)
    moved = tmp_path / "moved"
    thumb = generate_thumbnail(_make_jpeg(100, 80), 64)
    assert thumb is not None
    token_hex = thumbs_mod.secrets.token_hex

    def swap_then_name(nbytes: int) -> str:
        # A local writer swaps the cache folder for a link once it was checked.
        cache_root.rename(moved)
        try:
            cache_root.symlink_to(outside, target_is_directory=True)
        except OSError:
            moved.rename(cache_root)
            pytest.skip("symlinks are unavailable")
        return token_hex(nbytes)

    monkeypatch.setattr(thumbs_mod.secrets, "token_hex", swap_then_name)
    write_cached_thumbnail(cache_root, person_id, "b" * 32, 64, thumb)

    assert not list((outside / person_id).iterdir())

"""HTTP endpoints for reading, uploading, and removing a person's avatar photo."""

from __future__ import annotations

import os
import re
from contextlib import ExitStack
from email.message import Message
from email.utils import formatdate, parsedate_to_datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO

from wgsextract_cli.core.person_photo import (
    MAX_PHOTO_BYTES,
    SNIFF_BYTES,
    PhotoChangedError,
    detect_person_photo,
    open_person_photo,
    photo_etag,
    remove_person_photo,
    sniff_image_type,
    write_person_photo,
)
from wgsextract_cli.core.photo_thumbnails import (
    THUMBNAIL_SIZES,
    generate_thumbnail,
    has_thumbnail_encoder,
    invalidate_person_thumbnails,
    read_cached_thumbnail,
    remember_thumbnail_decode_failure,
    thumbnail_cache_dir,
    thumbnail_decode_failed,
    write_cached_thumbnail,
)
from wgsextract_cli.policy import load_default_policy

from .http_request import body_length, read_request_body
from .library_browse import (
    canonical_library_scope,
    require_local_library_edit,
    state_dir_in_library_roots,
)
from .operations import PathGuard, RequestError
from .viewer_files import CHUNK_BYTES

if TYPE_CHECKING:
    from .http_api import Handler

_ALLOWED_PHOTO_MEDIA_TYPES = (
    load_default_policy().limits.person_photo.allowed_media_types
)
ALLOWED_UPLOAD_CONTENT_TYPES = frozenset(
    {"application/octet-stream", *_ALLOWED_PHOTO_MEDIA_TYPES}
)
PHOTO_UPLOAD_TIMEOUT_SECONDS = 30.0
_CACHE_CONTROL = "private, no-cache"


def _media_type(headers: Message[str, str]) -> str:
    return headers.get("Content-Type", "").split(";", 1)[0].strip().lower()


def require_photo_upload_headers(headers: Message[str, str]) -> None:
    content_type = _media_type(headers)
    if content_type not in ALLOWED_UPLOAD_CONTENT_TYPES:
        raise RequestError(
            415,
            "unsupported_media_type",
            "Upload a JPEG, PNG, WebP, GIF, AVIF, or HEIC image.",
        )
    length = body_length(headers, max_bytes=MAX_PHOTO_BYTES)
    if length == 0:
        raise RequestError(400, "usage", "Photo upload cannot be empty.")


def _check_mutation_access(http: Handler, query: dict[str, list[str]]) -> None:
    require_local_library_edit(http, query, subject="Photo edits")


def _resolve_person_folder(
    http: Handler, person_id: str, *, require_folder_conflict: bool = False
) -> tuple[Path, str, PathGuard]:
    server = http.server
    guard = canonical_library_scope(server.guard)
    registry = server.library_registry.read_registry()
    edit = registry.people.get(person_id, {})
    if edit.get("removed"):
        raise RequestError(404, "not_found", "This person is no longer available.")
    found = server.library_registry.resolve_person_folder(person_id, guard)
    if found is None:
        if require_folder_conflict and any(
            assignment.get("person") == person_id
            for assignment in registry.assignments.values()
        ):
            raise RequestError(
                409,
                "no_person_folder",
                "This person does not have a folder for a photo.",
            )
        raise RequestError(404, "not_found", "This person is no longer available.")
    owner, scanned_name = found
    person_name = edit.get("name", scanned_name)
    if not guard.allows(owner):
        raise RequestError(
            403, "path_not_allowed", "Person folder is outside allowed roots."
        )
    return owner, person_name, guard


def _etag_matches(header: str | None, etag: str) -> bool:
    if not header:
        return False
    for raw in header.split(","):
        token = raw.strip()
        if token == "*":
            return True
        if token.startswith("W/"):
            token = token[2:].strip()
        if token == etag:
            return True
    return False


def _not_modified_since(header: str | None, mtime: float) -> bool:
    if not header:
        return False
    try:
        since = parsedate_to_datetime(header)
    except (TypeError, ValueError, OverflowError):
        return False
    if since is None:
        return False
    return int(mtime) <= int(since.timestamp())


def _file_version(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def serve_person_photo(
    http: Handler, match: re.Match[str], query: dict[str, list[str]]
) -> None:
    try:
        _serve_person_photo(http, match["id"], query)
    except (OSError, ValueError, RequestError):
        if not http.response_started:
            raise
        http.abort_response()


def _parse_photo_query(query: dict[str, list[str]]) -> int | None:
    if not query:
        return None
    if set(query) - {"v", "size"}:
        raise RequestError(
            400, "usage", "Expected only optional cache-buster (v) and size parameters."
        )
    if "v" in query and len(query["v"]) != 1:
        raise RequestError(400, "usage", "Expected at most one cache-buster parameter.")
    if "size" not in query:
        return None
    if len(query["size"]) != 1:
        raise RequestError(400, "usage", "Expected at most one thumbnail size.")
    raw_size = query["size"][0]
    if raw_size not in {str(size) for size in THUMBNAIL_SIZES}:
        raise RequestError(400, "usage", "Thumbnail size must be 64 or 256.")
    return int(raw_size)


def _send_not_modified(http: Handler, etag: str, last_modified: str) -> None:
    http.send_response(304)
    http.send_header("ETag", etag)
    http.send_header("Last-Modified", last_modified)
    http.send_header("Cache-Control", _CACHE_CONTROL)
    http.send_header("X-Content-Type-Options", "nosniff")
    http.end_headers()


def _is_not_modified(http: Handler, etag: str, mtime: float) -> bool:
    if_none_match = http.headers.get("If-None-Match")
    if if_none_match is not None:
        return _etag_matches(if_none_match, etag)
    return _not_modified_since(http.headers.get("If-Modified-Since"), mtime)


def _send_photo_headers(
    http: Handler,
    media_type: str,
    content_length: int,
    etag: str,
    last_modified: str,
) -> None:
    http.send_response(200)
    http.send_header("Content-Type", media_type)
    http.send_header("Content-Length", str(content_length))
    http.send_header("X-Content-Type-Options", "nosniff")
    http.send_header("Cache-Control", _CACHE_CONTROL)
    http.send_header("ETag", etag)
    http.send_header("Last-Modified", last_modified)
    http.end_headers()


def _read_verified_photo_bytes(
    file: BinaryIO,
    descriptor: int,
    size: int,
    version: tuple[int, int, int, int, int],
) -> bytes:
    file.seek(0)
    data = file.read(size + 1)
    if len(data) != size or _file_version(os.fstat(descriptor)) != version:
        raise RequestError(
            409,
            "file_changed",
            "Person photo changed while reading; try again.",
        )
    return data


def _send_photo_bytes(
    http: Handler,
    media_type: str,
    data: bytes,
    etag: str,
    mtime: float,
    last_modified: str,
) -> None:
    if _is_not_modified(http, etag, mtime):
        _send_not_modified(http, etag, last_modified)
        return
    _send_photo_headers(http, media_type, len(data), etag, last_modified)
    if http.command != "HEAD":
        http.wfile.write(data)


def _serve_person_photo(
    http: Handler, person_id: str, query: dict[str, list[str]]
) -> None:
    thumb_size = _parse_photo_query(query)
    owner, person_name, guard = _resolve_person_folder(http, person_id)
    detected = detect_person_photo(owner, person_name=person_name, allowed=guard.allows)
    if detected is None or detected.path.parent != owner:
        raise RequestError(404, "not_found", "No photo found for this person.")

    try:
        # Release the photo handle before sending final response bytes or
        # aborting so Windows callers can delete or rename the folder right
        # after the HTTP response completes without hitting WinError 32.
        with ExitStack() as stack:
            file, info = stack.enter_context(
                open_person_photo(owner, detected, allowed=guard.allows)
            )
            descriptor = file.fileno()
            head = file.read(SNIFF_BYTES)
            media_type = sniff_image_type(head)
            if media_type is None or media_type != detected.media_type:
                raise RequestError(
                    409,
                    "file_changed",
                    "Person photo changed while reading; try again.",
                )
            version = _file_version(info)
            if _file_version(os.fstat(descriptor)) != version:
                raise RequestError(
                    409,
                    "file_changed",
                    "Person photo changed while reading; try again.",
                )
            raw_etag = photo_etag(info)
            last_modified = formatdate(info.st_mtime, usegmt=True)

            if thumb_size is not None:
                cache_root = thumbnail_cache_dir(
                    http.server.library_registry.path.parent
                )
                thumb = read_cached_thumbnail(
                    cache_root, person_id, raw_etag, thumb_size
                )
                if thumb is not None:
                    stack.close()
                    _send_photo_bytes(
                        http,
                        thumb.media_type,
                        thumb.data,
                        f'"{raw_etag}-t{thumb_size}"',
                        info.st_mtime,
                        last_modified,
                    )
                    return
                if has_thumbnail_encoder() and not thumbnail_decode_failed(raw_etag):
                    raw_bytes = _read_verified_photo_bytes(
                        file, descriptor, info.st_size, version
                    )
                    stack.close()
                    thumb = generate_thumbnail(raw_bytes, thumb_size)
                    if thumb is None:
                        remember_thumbnail_decode_failure(raw_etag)
                        _send_photo_bytes(
                            http,
                            media_type,
                            raw_bytes,
                            f'"{raw_etag}"',
                            info.st_mtime,
                            last_modified,
                        )
                        return
                    if not state_dir_in_library_roots(http.server):
                        # Like edits, GETs never write into shared genome folders.
                        write_cached_thumbnail(
                            cache_root, person_id, raw_etag, thumb_size, thumb
                        )
                    _send_photo_bytes(
                        http,
                        thumb.media_type,
                        thumb.data,
                        f'"{raw_etag}-t{thumb_size}"',
                        info.st_mtime,
                        last_modified,
                    )
                    return

            etag = f'"{raw_etag}"'
            if _is_not_modified(http, etag, info.st_mtime):
                stack.close()
                _send_not_modified(http, etag, last_modified)
                return

            if http.command == "HEAD":
                stack.close()
                _send_photo_headers(http, media_type, info.st_size, etag, last_modified)
                return

            if info.st_size <= CHUNK_BYTES:
                data = _read_verified_photo_bytes(
                    file, descriptor, info.st_size, version
                )
                stack.close()
                _send_photo_headers(http, media_type, info.st_size, etag, last_modified)
                http.wfile.write(data)
                return

            _send_photo_headers(http, media_type, info.st_size, etag, last_modified)
            file.seek(0)
            remaining = info.st_size
            while remaining:
                chunk = file.read(min(CHUNK_BYTES, remaining))
                if not chunk or _file_version(os.fstat(descriptor)) != version:
                    stack.close()
                    http.abort_response()
                    return
                remaining -= len(chunk)
                if remaining == 0:
                    stack.close()
                http.wfile.write(chunk)
    except FileNotFoundError:
        raise RequestError(
            404, "not_found", "No photo found for this person."
        ) from None
    except PhotoChangedError:
        raise RequestError(
            409, "file_changed", "Person photo changed while reading; try again."
        ) from None
    except PermissionError:
        raise RequestError(
            403, "path_not_allowed", "Person photo is not accessible."
        ) from None


def upload_person_photo(
    http: Handler, match: re.Match[str], query: dict[str, list[str]]
) -> None:
    _check_mutation_access(http, query)
    require_photo_upload_headers(http.headers)
    raw = read_request_body(
        http, max_bytes=MAX_PHOTO_BYTES, timeout=PHOTO_UPLOAD_TIMEOUT_SECONDS
    )
    if not raw:
        raise RequestError(400, "usage", "Photo upload cannot be empty.")
    if sniff_image_type(raw[:SNIFF_BYTES]) is None:
        raise RequestError(
            415,
            "unsupported_media_type",
            "Unsupported image format. Choose a JPEG, PNG, WebP, GIF, AVIF, or HEIC image.",
        )
    owner, _person_name, guard = _resolve_person_folder(
        http, match["id"], require_folder_conflict=True
    )
    try:
        saved = write_person_photo(owner, raw, allowed=guard.allows)
    except ValueError as error:
        raise RequestError(415, "unsupported_media_type", str(error)) from None
    except PermissionError as error:
        raise RequestError(403, "path_not_allowed", str(error)) from None
    except OSError as error:
        raise RequestError(
            500, "io_error", f"Could not save person photo: {error.strerror or error}"
        ) from None
    invalidate_person_thumbnails(
        thumbnail_cache_dir(http.server.library_registry.path.parent), match["id"]
    )
    http.server.library_registry.invalidate_cache()
    http._send_json(200, {"avatar": saved.to_wire()})


def delete_person_photo(
    http: Handler, match: re.Match[str], query: dict[str, list[str]]
) -> None:
    _check_mutation_access(http, query)
    owner, person_name, guard = _resolve_person_folder(
        http, match["id"], require_folder_conflict=True
    )
    try:
        removed = remove_person_photo(owner, allowed=guard.allows)
    except PermissionError as error:
        raise RequestError(403, "path_not_allowed", str(error)) from None
    except OSError as error:
        raise RequestError(
            500, "io_error", f"Could not remove person photo: {error.strerror or error}"
        ) from None
    invalidate_person_thumbnails(
        thumbnail_cache_dir(http.server.library_registry.path.parent), match["id"]
    )
    http.server.library_registry.invalidate_cache()
    next_photo = detect_person_photo(
        owner, person_name=person_name, allowed=guard.allows
    )
    http._send_json(
        200,
        {
            "removed": removed,
            "avatar": next_photo.to_wire() if next_photo else None,
        },
    )


def person_photo_openapi(
    pattern: str,
    response: Any,
    errors: Any,
) -> dict[str, Any]:
    id_param = {
        "name": "id",
        "in": "path",
        "required": True,
        "schema": {"type": "string", "pattern": f"^{pattern}$"},
    }
    cache_param = {
        "name": "v",
        "in": "query",
        "required": False,
        "schema": {"type": "string"},
    }
    size_param = {
        "name": "size",
        "in": "query",
        "required": False,
        "schema": {"type": "integer", "enum": sorted(THUMBNAIL_SIZES)},
    }
    image_content = {
        media_type: {"schema": {"type": "string", "format": "binary"}}
        for media_type in sorted(_ALLOWED_PHOTO_MEDIA_TYPES)
    }
    upload_content = {
        media_type: {"schema": {"type": "string", "format": "binary"}}
        for media_type in sorted(ALLOWED_UPLOAD_CONTENT_TYPES)
    }
    return {
        "get": {
            "operationId": "get_person_photo",
            "summary": "Read the detected photo for a person",
            "parameters": [id_param, cache_param, size_param],
            "responses": {
                "200": {
                    "description": "The detected image bytes",
                    "content": image_content,
                },
                "304": {"description": "Not Modified"},
                **errors(400, 401, 403, 404, 409, 503),
            },
        },
        "head": {
            "operationId": "head_person_photo",
            "summary": "Check cache validators and type of a person's photo",
            "parameters": [id_param, cache_param, size_param],
            "responses": {
                "200": {"description": "Photo metadata headers"},
                "304": {"description": "Not Modified"},
                **errors(400, 401, 403, 404, 409, 503),
            },
        },
        "post": {
            "operationId": "upload_person_photo",
            "summary": "Save an uploaded photo as person_photo.<ext> in the person's folder",
            "parameters": [id_param],
            "requestBody": {"required": True, "content": upload_content},
            "responses": {
                "200": response("The saved avatar metadata", "LibraryAvatarUpdate"),
                **errors(400, 401, 403, 404, 409, 411, 413, 415),
            },
        },
        "delete": {
            "operationId": "delete_person_photo",
            "summary": "Remove uploaded person_photo.* files from the person's folder",
            "parameters": [id_param],
            "responses": {
                "200": response(
                    "Removal status and any remaining detected avatar",
                    "LibraryAvatarRemoval",
                ),
                **errors(400, 401, 403, 404, 409),
            },
        },
    }

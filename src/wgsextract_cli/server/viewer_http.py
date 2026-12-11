"""Viewer-only HTTP range and preflight responses."""

from __future__ import annotations

import hashlib
import os
from typing import TYPE_CHECKING

from .request_validation import RequestError
from .viewer_files import CHUNK_BYTES, byte_range, open_viewer_file

if TYPE_CHECKING:
    from .http_api import Handler


def preflight(handler: Handler) -> None:
    handler.close_connection = True
    try:
        path = handler._request_url().path
        handler._check_request(path, preflight=True)
        if path != "/v1/viewer-file" or not handler.server.viewer_files:
            raise RequestError(404, "not_found", "Viewer files are disabled.")
        origin = handler.headers.get("Origin")
        if not origin or handler.headers.get("Access-Control-Request-Method") not in (
            "GET",
            "HEAD",
        ):
            raise RequestError(403, "bad_origin", "Viewer preflight is refused.")
        requested = (
            handler.headers.get("Access-Control-Request-Headers", "").lower().split(",")
        )
        if any(
            value.strip() not in ("authorization", "range")
            for value in requested
            if value.strip()
        ):
            raise RequestError(
                403, "bad_headers", "Viewer preflight headers are refused."
            )
        handler._send_json(
            200,
            {},
            Access_Control_Allow_Origin=origin,
            Access_Control_Allow_Methods="GET, HEAD",
            Access_Control_Allow_Headers="Authorization, Range",
            Vary="Origin",
            Connection="close",
        )
    except RequestError as error:
        handler._send_error(error)


def serve_file(handler: Handler, query: dict[str, list[str]]) -> None:
    try:
        _serve_file(handler, query)
    except (OSError, ValueError, RequestError):
        if not handler.response_started:
            raise
        handler.abort_response()


def _file_version(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _serve_file(handler: Handler, query: dict[str, list[str]]) -> None:
    if not handler.server.viewer_files:
        raise RequestError(404, "not_found", "Viewer files are disabled.")
    values = query.get("path", [])
    if len(values) != 1:
        raise RequestError(400, "usage", "Supply exactly one absolute file path.")
    with open_viewer_file(values[0], handler.server.guard) as file:
        descriptor = file.fileno()
        info = os.fstat(descriptor)
        size = info.st_size
        version = _file_version(info)
        etag = hashlib.sha256(repr(version).encode("ascii")).hexdigest()
        selected = byte_range(
            handler.headers.get("Range"), size, bodyless=handler.command == "HEAD"
        )
        handler.send_response(
            416 if selected is None else (206 if selected[2] else 200)
        )
        handler.send_header("Content-Type", "application/octet-stream")
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("X-Content-Type-Options", "nosniff")
        handler.send_header("Accept-Ranges", "bytes")
        handler.send_header("ETag", f'"{etag}"')
        origin = handler.headers.get("Origin")
        if origin:
            handler.send_safe_header("Access-Control-Allow-Origin", origin)
            handler.send_header(
                "Access-Control-Expose-Headers",
                "Content-Length, Content-Range, Accept-Ranges, ETag",
            )
            handler.send_header("Vary", "Origin")
        if selected is None:
            handler.send_header("Content-Range", f"bytes */{size}")
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return
        start, end, partial = selected
        remaining = max(0, end - start + 1)
        handler.send_header("Content-Length", str(remaining))
        if partial:
            handler.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        handler.end_headers()
        if handler.command == "HEAD":
            return
        file.seek(start)
        while remaining:
            chunk = file.read(min(CHUNK_BYTES, remaining))
            if not chunk or _file_version(os.fstat(descriptor)) != version:
                handler.abort_response()
                return
            handler.wfile.write(chunk)
            remaining -= len(chunk)


def openapi_path() -> dict[str, object]:
    return {
        method: {
            "operationId": f"{method}_viewer_file",
            "summary": "Read guarded viewer file bytes (default off)",
            "description": "Requires server.viewer_files and bearer authentication. "
            "GET is limited to 64 MiB per closed byte range, or 32 MiB for whole "
            "files, suffix and open-ended ranges. HEAD reports the length with "
            "no size limit.",
            "parameters": [
                {
                    "name": "path",
                    "in": "query",
                    "required": True,
                    "schema": {"type": "string"},
                },
                {"name": "Range", "in": "header", "schema": {"type": "string"}},
            ],
            "responses": {
                code: {
                    "description": description,
                    **(
                        {
                            "content": {
                                "application/octet-stream": {
                                    "schema": {"type": "string", "format": "binary"}
                                }
                            }
                        }
                        if code in ("200", "206") and method == "get"
                        else {}
                    ),
                }
                for code, description in (
                    ("200", "Whole file"),
                    ("206", "Byte range"),
                    ("400", "Invalid request"),
                    ("401", "Token required"),
                    ("403", "Rejected path, Host or Origin"),
                    ("404", "Disabled or missing file"),
                    ("409", "File changed"),
                    ("416", "Unsatisfiable range"),
                    ("503", "Safe viewer file opens unavailable on this platform"),
                )
            },
        }
        for method in ("get", "head")
    }

"""HTTP API body framing and content-type validation before reading the body."""

from __future__ import annotations

import hmac
import json
import re
from email.message import Message
from typing import TYPE_CHECKING

from .listener import check_headers, check_singletons
from .operations import RequestError

if TYPE_CHECKING:
    from .http_api import Handler
    from .http_limits import LimitedHandler

MAX_BODY_BYTES = 1 << 20
BODY_TIMEOUT_SECONDS = 10.0
ERROR_DRAIN_MAX_BYTES = 64 * 1024
ERROR_DRAIN_TIMEOUT_SECONDS = 1.0


def check_http_singletons(headers: Message[str, str]) -> None:
    check_singletons(
        lambda name: headers.get_all(name, []),
        "Range",
        "Last-Event-ID",
        "X-WGSE-Job-ID",
        "Content-Type",
        "Expect",
        "Access-Control-Request-Method",
        "Access-Control-Request-Headers",
    )


def body_length(
    headers: Message[str, str],
    *,
    required: bool = True,
    max_bytes: int = MAX_BODY_BYTES,
) -> int:
    if "Transfer-Encoding" in headers:
        raise RequestError(400, "bad_length", "Transfer-Encoding is not supported.")
    lengths = headers.get_all("Content-Length", [])
    if not lengths:
        if not required:
            return 0
        raise RequestError(411, "bad_length", "Content-Length is required.")
    value = lengths[0].strip(" \t")
    if len(lengths) != 1 or not re.fullmatch(r"[0-9]+", value):
        raise RequestError(400, "bad_length", "Invalid Content-Length.")
    # Strip leading zeros, then bound before int() on all Python versions.
    digits = value.lstrip("0")
    if len(digits) > len(str(max_bytes)):
        raise RequestError(413, "too_large", "The request body is too large.")
    length = int(digits or "0")
    if length > max_bytes:
        raise RequestError(413, "too_large", "The request body is too large.")
    return length


def require_json(headers: Message[str, str]) -> None:
    content_type = headers.get("Content-Type", "")
    if content_type.split(";")[0].strip().lower() != "application/json":
        raise RequestError(415, "not_json", "Send the parameters as application/json.")


def decode_body(raw: bytes, headers: Message[str, str]) -> object:
    if not raw:
        return {}
    require_json(headers)
    try:
        return json.loads(raw)
    except (ValueError, RecursionError) as error:
        raise RequestError(400, "bad_json", f"Invalid JSON: {error}") from None


def read_request_body(
    handler: LimitedHandler,
    *,
    max_bytes: int = MAX_BODY_BYTES,
    timeout: float = BODY_TIMEOUT_SECONDS,
) -> bytes:
    length = body_length(handler.headers, max_bytes=max_bytes)
    raw = handler.read_body(length, timeout=timeout) if length else b""
    if len(raw) != length:
        raise RequestError(400, "bad_length", "Incomplete request body.")
    return raw


def read_json_body(handler: LimitedHandler) -> object:
    return decode_body(read_request_body(handler), handler.headers)


def drain_unread_body(
    handler: LimitedHandler,
    *,
    max_bytes: int | None = None,
    timeout: float | None = None,
) -> None:
    """Drain a small unread fixed-length body before closing on an error.

    Closing a socket while request bytes remain unread can trigger a TCP RST
    on Windows before the client reads the error response. Never wait on
    chunked, invalid, or oversized bodies.
    """
    if handler.body_read:
        return
    limit = ERROR_DRAIN_MAX_BYTES if max_bytes is None else max_bytes
    drain_timeout = ERROR_DRAIN_TIMEOUT_SECONDS if timeout is None else timeout
    try:
        length = body_length(handler.headers, required=False, max_bytes=limit)
    except RequestError:
        return
    if length:
        handler.drain_body(length, timeout=drain_timeout)


def check_request(handler: Handler, path: str, *, preflight: bool = False) -> None:
    check_http_singletons(handler.headers)
    server = handler.server
    viewer = path == "/v1/viewer-file"
    scheme, _, sent = handler.headers.get("Authorization", "").partition(" ")
    desktop_token = server.desktop_token
    handler.desktop_session = bool(
        not preflight
        and desktop_token
        and scheme.lower() == "bearer"
        and hmac.compare_digest(sent.strip().encode(), desktop_token.encode())
        and not any(
            name.lower() == "forwarded" or name.lower().startswith("x-forwarded-")
            for name in handler.headers
        )
    )
    check_headers(
        handler.headers.get,
        server.hosts,
        None
        if preflight or (path == "/v1/health" and server.loopback)
        else desktop_token
        if handler.desktop_session
        else server.token,
        "server.json",
        server.allowed_origins if viewer or not server.loopback else None,
    )
    if handler.command != "POST":
        require_empty_body(handler.headers)


def require_empty_body(headers: Message[str, str]) -> None:
    if body_length(headers, required=False):
        raise RequestError(400, "bad_length", "This route does not accept a body.")

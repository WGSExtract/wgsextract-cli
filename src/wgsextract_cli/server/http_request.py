"""HTTP API body framing and content-type validation before reading the body."""

from __future__ import annotations

import re
from email.message import Message

from .listener import check_singletons
from .operations import RequestError

MAX_BODY_BYTES = 1 << 20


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


def body_length(headers: Message[str, str], *, required: bool = True) -> int:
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
    if len(digits) > len(str(MAX_BODY_BYTES)):
        raise RequestError(413, "too_large", "The request body is too large.")
    length = int(digits or "0")
    if length > MAX_BODY_BYTES:
        raise RequestError(413, "too_large", "The request body is too large.")
    return length


def require_json(headers: Message[str, str]) -> None:
    content_type = headers.get("Content-Type", "")
    if content_type.split(";")[0].strip().lower() != "application/json":
        raise RequestError(415, "not_json", "Send the parameters as application/json.")

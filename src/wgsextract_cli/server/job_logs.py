"""Read a snapshot of a worker log without buffering the entire response."""

from __future__ import annotations

import codecs
import hashlib
import io
import os
import re
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO

from wgsextract_cli.policy import load_default_policy

from .operations import PathGuard, RequestError
from .viewer_files import byte_range, open_viewer_file

if TYPE_CHECKING:
    from .http_api import Handler

DEFAULT_LOG_PREVIEW_TAIL_LINES = (
    load_default_policy().limits.jobs.log_preview_tail_lines
)
_BLOCK_BYTES = 64 * 1024
_NEWLINES = re.compile(rb"\r\n?|\n")


def _tail_start(log: BinaryIO, size: int, tail: int, floor: int) -> int:
    end = size
    next_starts_with_lf = False
    while end > floor:
        start = max(floor, end - _BLOCK_BYTES)
        log.seek(start)
        block = log.read(end - start)
        # A CRLF split between blocks was already counted in the later block.
        scan = block[:-1] if next_starts_with_lf and block.endswith(b"\r") else block
        for newline in reversed(list(_NEWLINES.finditer(scan))):
            offset = start + newline.end()
            if offset < size:
                tail -= 1
                if not tail:
                    return offset
        next_starts_with_lf = block.startswith(b"\n")
        end = start
    return floor


def _chunks(log: BinaryIO, remaining: int) -> Iterator[bytes]:
    decoder = io.IncrementalNewlineDecoder(
        codecs.getincrementaldecoder("utf-8")(errors="replace"), translate=True
    )
    ended_line = False
    while remaining and (block := log.read(min(remaining, _BLOCK_BYTES))):
        remaining -= len(block)
        text = decoder.decode(block)
        if text:
            yield text.encode()
            ended_line = text.endswith("\n")
    last = decoder.decode(b"", final=True)
    if last:
        yield last.encode()
        ended_line = last.endswith("\n")
    if not ended_line:
        yield b"\n"


@contextmanager
def _open_log(path: Path) -> Iterator[BinaryIO]:
    if path.is_symlink() or path.parent.resolve() != path.parent:
        raise RequestError(
            403, "path_not_allowed", "The job log is not a regular saved file."
        )
    with ExitStack() as stack:
        try:
            log = stack.enter_context(
                open_viewer_file(
                    str(path),
                    PathGuard([path.parent]),
                    share_write=True,
                    share_delete=True,
                )
            )
        except RequestError as error:
            if error.status != 404:
                raise
            log = stack.enter_context(io.BytesIO())
        yield log


def serve_raw_log(handler: Handler, path: Path) -> None:
    with _open_log(path) as log:
        if isinstance(log, io.BytesIO):
            size = 0
            version = (0, 0, 0, 0)
        else:
            info = os.fstat(log.fileno())
            size = info.st_size
            version = (info.st_dev, info.st_ino, size, info.st_mtime_ns)
        etag = '"' + hashlib.sha256(repr(version).encode()).hexdigest() + '"'
        supplied = handler.headers.get("If-Range")
        selection = byte_range(
            handler.headers.get("Range") if supplied in (None, etag) else None,
            size,
            unlimited=True,
        )
        handler.send_response(416 if not selection else 206 if selection[2] else 200)
        handler.send_header("Content-Type", "application/octet-stream")
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Accept-Ranges", "bytes")
        handler.send_header("ETag", etag)
        if not selection:
            handler.send_header("Content-Range", f"bytes */{size}")
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return
        start, end, partial = selection
        remaining = max(0, end - start + 1)
        handler.send_header("Content-Length", str(remaining))
        if partial:
            handler.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        handler.end_headers()
        if handler.command == "HEAD":
            return
        log.seek(start)
        while remaining:
            block = log.read(min(remaining, _BLOCK_BYTES))
            if not block:
                handler.abort_response()
                return
            handler.wfile.write(block)
            remaining -= len(block)


@contextmanager
def read_job_log(
    path: Path, tail: int, max_bytes: int = 0
) -> Iterator[tuple[Iterator[bytes], bool]]:
    """Yield UTF-8 log chunks and whether the snapshot omits earlier output."""
    with _open_log(path) as log:
        size = log.seek(0, io.SEEK_END)
        # Limit the backward scan too: a tool can write arbitrarily long lines.
        floor = max(0, size - max_bytes) if max_bytes else 0
        start = _tail_start(log, size, tail, floor) if tail else floor
        log.seek(start)
        if start == floor and start:
            # Skip any UTF-8 continuation bytes where the byte cap cut a character.
            for _ in range(3):
                if not (byte := log.read(1)) or byte[0] & 0xC0 != 0x80:
                    break
                start += 1
            log.seek(start)
        yield (_chunks(log, size - start) if start < size else iter(()), start > 0)


def job_log_openapi(job_id: dict[str, Any], errors: dict[str, Any]) -> dict[str, Any]:
    raw_type: dict[str, Any] = {"application/octet-stream": {}}
    invalid_range = {"description": "Unsatisfiable raw log byte range"}
    return {
        "parameters": [
            job_id,
            {
                "name": "raw",
                "in": "query",
                "description": "Use raw=1 for the saved bytes and a single HTTP byte range; do not combine with tail or max_bytes.",
                "schema": {"type": "string", "const": "1"},
            },
            {
                "name": "tail",
                "in": "query",
                "description": "Number of lines to return; 0 returns the full log.",
                "schema": {
                    "type": "integer",
                    "minimum": 0,
                    "default": DEFAULT_LOG_PREVIEW_TAIL_LINES,
                },
            },
            {
                "name": "max_bytes",
                "in": "query",
                "description": "Limit source bytes read from the end; 0 means no limit.",
                "schema": {"type": "integer", "minimum": 0, "default": 0},
            },
        ],
        "get": {
            "operationId": "job_log",
            "summary": "Preview the job log or read its raw bytes; logs with local submission details require loopback",
            "responses": {
                "200": {
                    "description": "Log text or raw bytes",
                    "content": {"text/plain": {}, **raw_type},
                    "headers": {
                        "X-WGSE-Log-Truncated": {
                            "description": "1 when earlier log text was omitted; 0 otherwise.",
                            "schema": {"type": "string", "enum": ["0", "1"]},
                        }
                    },
                },
                "206": {"description": "Requested raw log range", "content": raw_type},
                "416": invalid_range,
                **errors,
            },
        },
        "head": {
            "operationId": "head_job_log",
            "summary": "Check the length or a byte range of the raw log (raw=1)",
            "responses": {
                "200": {"description": "Raw log metadata"},
                "206": {"description": "Requested raw log range metadata"},
                "416": invalid_range,
                **errors,
            },
        },
    }

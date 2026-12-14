from __future__ import annotations

import logging
import re
import time
import urllib.parse
from collections.abc import Callable, Iterable
from email.message import Message
from typing import BinaryIO, Protocol

ProgressCallback = Callable[[int, int, float], None]
# Process-wide gate for HEAD size probes before segmented downloads (disabled in
# tests/conftest.py so tests that mock urlopen stay off the network without
# conftest importing core.ref_library.segmented).
SEGMENTED_SIZE_PROBES_ENABLED: bool = True


def retryable_http_status(code: int) -> bool:
    """Retry throttling and server errors, not other client errors."""
    return code == 429 or 500 <= code < 600


# Malformed URLs can contain spaces/quotes; do not expose their query tails.
_URL_PATTERN = re.compile(
    r"\b[a-zA-Z][a-zA-Z0-9+.-]*://[^\r\n<>]+?"
    r"(?=\b[a-zA-Z][a-zA-Z0-9+.-]*://|[\r\n<>]|$)"
)


def redact_url(url: str) -> str:
    """Display a known URL's location without credentials or signed queries."""
    try:
        parsed = urllib.parse.urlsplit(url)
        return urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc.rsplit("@", 1)[-1], parsed.path, "", "")
        )
    except ValueError:
        return "<redacted-url>"


def redact_urls(text: str, *, sources: Iterable[str] = ()) -> str:
    """Keep URL locations in diagnostics without credentials or signed queries."""
    text = _URL_PATTERN.sub(lambda match: redact_url(match.group()), text)
    # Client errors may echo a relative request path or credentials without a URL.
    for source in sources:
        try:
            parsed = urllib.parse.urlsplit(source)
            if parsed.scheme not in {"http", "https", "ftp"}:
                continue
            parts = [parsed.username, parsed.password, parsed.query, parsed.fragment]
            parts.extend(value for _, value in urllib.parse.parse_qsl(parsed.query))
        except ValueError:
            continue
        for value in sorted({part for part in parts if part}, key=len, reverse=True):
            decoded = urllib.parse.unquote(value)
            for secret in (value, decoded, repr(value)[1:-1], repr(decoded)[1:-1]):
                text = text.replace(secret, "<redacted>")
    return text


class DownloadCancelled(Exception):
    """Raised when a cancellable download is interrupted."""


class DownloadIncomplete(OSError):
    """The server closed the connection before sending the whole body."""


class DownloadResponse(Protocol):
    def read(self, size: int = -1) -> bytes: ...

    def info(self) -> Message: ...


class CancelEvent(Protocol):
    def is_set(self) -> bool: ...


def format_bytes(value: int | float) -> str:
    """Return a compact byte count for user-facing progress output."""
    amount = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if amount < 1024 or unit == "TiB":
            if unit == "B":
                return f"{int(amount)} {unit}"
            return f"{amount:.1f} {unit}"
        amount /= 1024
    return f"{amount:.1f} TiB"


def require_http_url(url: str, label: str = "download URL") -> None:
    """Reject URL schemes that should not be opened by network download paths."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError(
            f"Unsupported {label} scheme '{parsed.scheme}' for {redact_urls(url)!r}"
        )


class PercentProgressLogger:
    """Log download progress at newline-friendly percentage intervals."""

    def __init__(
        self,
        label: str = "Download",
        *,
        step_percent: int = 10,
        min_unknown_interval: float = 10.0,
        logger: logging.Logger | None = None,
    ) -> None:
        if step_percent <= 0:
            raise ValueError("step_percent must be greater than zero")
        self.label = label
        self.step_percent = step_percent
        self.min_unknown_interval = min_unknown_interval
        self.logger = logger or logging.getLogger(__name__)
        self._next_percent = step_percent
        self._last_unknown_report = 0.0

    def __call__(self, downloaded: int, total_size: int, speed: float) -> None:
        if total_size > 0:
            percent = min(100, int(downloaded * 100 / total_size))
            if percent < self._next_percent:
                return

            report_percent = min(
                100, (percent // self.step_percent) * self.step_percent
            )
            if report_percent < self._next_percent:
                report_percent = self._next_percent
            self.logger.info(
                "%s download progress: %d%% (%s / %s, %s/s)",
                self.label,
                report_percent,
                format_bytes(downloaded),
                format_bytes(total_size),
                format_bytes(speed),
            )
            self._next_percent = report_percent + self.step_percent
            return

        now = time.monotonic()
        if (
            self._last_unknown_report
            and now - self._last_unknown_report < self.min_unknown_interval
        ):
            return
        self._last_unknown_report = now
        self.logger.info(
            "%s download progress: %s downloaded (%s/s)",
            self.label,
            format_bytes(downloaded),
            format_bytes(speed),
        )

    def report_complete(self, downloaded: int, total_size: int, speed: float) -> None:
        if total_size > 0:
            return
        self.logger.info(
            "%s download complete: %s downloaded (%s/s)",
            self.label,
            format_bytes(downloaded),
            format_bytes(speed),
        )


def report_transfer(label: str, done: int, total: int, speed: float) -> None:
    from wgsextract_cli.core.operation_signals import report

    report(
        "download",
        label,
        min(1.0, done / total) if total else None,
        step=f"download:{label}",
        bytes_done=done,
        bytes_total=total or None,
        eta_s=max(0, total - done) / speed if total and speed > 0 else None,
    )


def copy_response_to_file(
    response: DownloadResponse,
    output: BinaryIO,
    *,
    initial_size: int = 0,
    resource_size: int | None = None,
    progress_callback: ProgressCallback | None = None,
    progress_label: str = "Download",
    cancel_event: CancelEvent | None = None,
    chunk_size: int = 1024 * 256,
) -> None:
    """Stream a URL response and report progress against the full resource.

    The resource size may come from Content-Range; Content-Length counts
    only this response's bytes and is checked separately for truncation.
    """
    if chunk_size <= 0:
        raise ValueError("chunk_size must be greater than zero")

    headers = response.info()
    content_length = _response_content_length(headers)
    total_size = (
        resource_size
        if resource_size is not None
        else initial_size + content_length
        if content_length > 0 and not (headers and headers.get("Content-Range"))
        else 0
    )
    bytes_downloaded = initial_size
    start_time = time.monotonic()
    default_progress = (
        PercentProgressLogger(progress_label) if progress_callback is None else None
    )
    last_report = start_time
    last_reported_bytes = bytes_downloaded

    report_transfer(progress_label, bytes_downloaded, total_size, 0)
    while True:
        if cancel_event and cancel_event.is_set():
            raise DownloadCancelled("Download cancelled by user.")

        chunk = response.read(chunk_size)
        if not chunk:
            break

        output.write(chunk)
        bytes_downloaded += len(chunk)
        now = time.monotonic()
        elapsed = now - start_time
        speed = (bytes_downloaded - initial_size) / elapsed if elapsed > 0 else 0.0
        more_expected = (
            bytes_downloaded < total_size
            if total_size > 0
            else content_length == 0 or bytes_downloaded - initial_size < content_length
        )
        # Emit the first in-progress chunk immediately so a transfer that stalls
        # or cancels before 0.5 s does not remain reported at initial_size.
        if now - last_report >= 0.5 or (
            last_reported_bytes == initial_size and more_expected
        ):
            report_transfer(progress_label, bytes_downloaded, total_size, speed)
            last_report = now
            last_reported_bytes = bytes_downloaded

        if progress_callback is not None:
            progress_callback(bytes_downloaded, total_size, speed)
        if default_progress is not None:
            default_progress(bytes_downloaded, total_size, speed)

    # http.client returns a short body without raising when the connection
    # closes early, so a cut-off download would otherwise look complete.
    received = bytes_downloaded - initial_size
    if content_length > 0 and received < content_length:
        raise DownloadIncomplete(
            f"{progress_label}: connection closed after {format_bytes(received)} "
            f"of {format_bytes(content_length)}"
        )
    elapsed = time.monotonic() - start_time
    speed = received / elapsed if elapsed > 0 else 0.0
    if last_reported_bytes != bytes_downloaded:
        report_transfer(progress_label, bytes_downloaded, total_size, speed)
    if default_progress is not None:
        default_progress.report_complete(bytes_downloaded, total_size, speed)


def _response_content_length(headers: Message | dict[str, str] | None) -> int:
    if headers is None:
        return 0
    try:
        value = headers.get("Content-Length", 0)
    except AttributeError:
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0

from __future__ import annotations

import dataclasses
import ipaddress
import logging
import math
import re
import threading
import time
import urllib.parse
from collections import deque
from collections.abc import Callable, Iterable
from email.message import Message
from typing import BinaryIO, Protocol

from wgsextract_cli.core import execution_context
from wgsextract_cli.core.execution_context import context_thread

ProgressCallback = Callable[[int, int, float], None]
# Process-wide gate for HEAD size probes before segmented downloads (disabled in
# tests/conftest.py so tests that mock urlopen stay off the network without
# conftest importing core.ref_library.segmented).
SEGMENTED_SIZE_PROBES_ENABLED: bool = True
RATE_WINDOW_SECONDS: float = 5.0
RATE_MIN_ELAPSED_SECONDS: float = 0.25
STALL_CHECK_INTERVAL_SECONDS: float = 1.0


def retryable_http_status(code: int) -> bool:
    """Retry throttling and server errors, not other client errors."""
    return code == 429 or 500 <= code < 600


# Malformed URLs can contain spaces/quotes; do not expose their query tails.
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_SCHEME_TAIL_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789+.-"
)
_URL_PATTERN = re.compile(
    r"\b[a-zA-Z][a-zA-Z0-9+.-]*://[^\r\n<>]+?"
    r"(?=\b[a-zA-Z][a-zA-Z0-9+.-]*://|[\r\n<>]|$)"
)


def _is_control_char(ch: str) -> bool:
    code = ord(ch)
    return code <= 0x1F or code == 0x7F


def _find_scheme_spans(text: str) -> list[tuple[int, int]]:
    """Locate ``scheme://`` prefixes in strict O(N) time without regex backtracking."""
    spans: list[tuple[int, int]] = []
    pos = 0
    prev_end = 0
    while True:
        sep = text.find("://", pos)
        if sep == -1:
            return spans
        pos = sep + 3
        run_start = sep
        while run_start > prev_end and text[run_start - 1] in _SCHEME_TAIL_CHARS:
            run_start -= 1
        for start in range(run_start, sep):
            ch = text[start]
            if (
                ch.isascii()
                and ch.isalpha()
                and (
                    start == 0
                    or not (text[start - 1].isalnum() or text[start - 1] == "_")
                )
            ):
                spans.append((start, sep + 3))
                break
        prev_end = sep + 3


def _redact_split_userinfo_urls(text: str) -> str:
    """Single-pass O(N) scan removing URLs whose userinfo contains control chars."""
    if not _CONTROL_CHAR_RE.search(text):
        return text
    spans = _find_scheme_spans(text)
    if not spans:
        return text
    out: list[str] = []
    pos = 0
    n = len(text)
    for i, (start, end_prefix) in enumerate(spans):
        if start < pos:
            continue
        next_start = spans[i + 1][0] if i + 1 < len(spans) else n
        idx = end_prefix
        saw_control = False
        at_idx = -1
        while idx < next_start:
            ch = text[idx]
            if ch in "/<>":
                break
            if ch == "@":
                if saw_control:
                    at_idx = idx
                    break
            elif _is_control_char(ch):
                saw_control = True
            idx += 1
        if at_idx == -1:
            continue
        # Bound the tail by both EOL/delimiters and the already-located next scheme
        # so every character in ``text`` is inspected at most once.
        end = at_idx + 1
        while end < next_start and text[end] not in "\r\n<>":
            end += 1
        out.append(text[pos:start])
        out.append("<redacted-url>")
        pos = end
    out.append(text[pos:])
    return "".join(out)


_SAFE_HOSTNAME_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*\.?$"
)


def redact_url(url: str) -> str:
    """Display a known URL's location without credentials or signed queries."""
    if _CONTROL_CHAR_RE.search(url):
        return "<redacted-url>"
    try:
        parsed = urllib.parse.urlsplit(url)
        return urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc.rsplit("@", 1)[-1], parsed.path, "", "")
        )
    except ValueError:
        return "<redacted-url>"


def redact_urls(text: str, *, sources: Iterable[str] = ()) -> str:
    """Keep URL locations in diagnostics without credentials or signed queries."""
    source_list = tuple(sources)
    for source in source_list:
        if _CONTROL_CHAR_RE.search(source):
            for variant in (source, repr(source)[1:-1]):
                if variant:
                    text = text.replace(variant, "<redacted-url>")
    if "://" in text:
        text = _redact_split_userinfo_urls(text)
        text = _URL_PATTERN.sub(lambda match: redact_url(match.group()), text)
    # Client errors may echo a relative request path or credentials without a URL.
    for source in source_list:
        cleaned_source = _CONTROL_CHAR_RE.sub("", source)
        try:
            parsed = urllib.parse.urlsplit(cleaned_source)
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


def format_transfer_rate(bytes_per_second: float) -> str:
    """Return a compact network transfer speed across B/s, KB/s, MB/s, GB/s."""
    amount = float(bytes_per_second)
    if not math.isfinite(amount) or amount <= 0:
        return "0 B/s"
    for unit in ("B/s", "KB/s", "MB/s", "GB/s", "TB/s"):
        if amount < 1000 or unit == "TB/s":
            if unit == "B/s":
                return f"{round(amount)} {unit}"
            return f"{amount:.1f} {unit}"
        amount /= 1000
    return f"{amount:.1f} TB/s"


def format_download_progress(
    bytes_done: int | None,
    bytes_total: int | None = None,
    bytes_per_second: float | None = None,
    *,
    label: str = "",
) -> str:
    """Format a compact CLI download progress summary with live speed."""
    parts: list[str] = []
    if bytes_done is not None:
        if bytes_total:
            parts.append(f"{format_bytes(bytes_done)} / {format_bytes(bytes_total)}")
        else:
            parts.append(format_bytes(bytes_done))
    if (
        bytes_per_second is not None
        and math.isfinite(bytes_per_second)
        and bytes_per_second > 0
    ):
        parts.append(format_transfer_rate(bytes_per_second))
    if not parts:
        return label
    return " · ".join(parts)


class TransferRateTracker:
    """Smooth transfer rate over freshly downloaded bytes (excluding resumed bytes).

    Uses a monotonic sliding window combined with an exponential moving average
    and withholds a rate until at least ``min_elapsed`` seconds have passed and
    fresh bytes have arrived, preventing initial 0 ms or resume spikes.
    """

    def __init__(
        self,
        initial_bytes: int = 0,
        *,
        started_at: float | None = None,
        window_seconds: float | None = None,
        min_elapsed: float | None = None,
        ema_alpha: float = 0.35,
    ) -> None:
        resolved_window = (
            RATE_WINDOW_SECONDS if window_seconds is None else window_seconds
        )
        resolved_min_elapsed = (
            RATE_MIN_ELAPSED_SECONDS if min_elapsed is None else min_elapsed
        )
        if resolved_window <= 0:
            raise ValueError("window_seconds must be greater than zero")
        if resolved_min_elapsed < 0:
            raise ValueError("min_elapsed must be non-negative")
        if not 0 < ema_alpha <= 1:
            raise ValueError("ema_alpha must be in (0, 1]")
        self._initial_bytes = max(0, initial_bytes)
        self._started_at = time.monotonic() if started_at is None else started_at
        self._last_progress_at = self._started_at
        self._window_seconds = resolved_window
        self._min_elapsed = resolved_min_elapsed
        self._ema_alpha = ema_alpha
        self._samples: deque[tuple[float, int]] = deque([(self._started_at, 0)])
        self._ema: float | None = None

    def update(self, total_bytes_done: int, now: float | None = None) -> float | None:
        timestamp = time.monotonic() if now is None else now
        transferred = max(0, total_bytes_done - self._initial_bytes)
        last_time, last_bytes = self._samples[-1]
        if timestamp < last_time:
            timestamp = last_time
        progressed = transferred > last_bytes
        if progressed:
            self._last_progress_at = timestamp
        if timestamp == last_time:
            if progressed:
                self._samples[-1] = (timestamp, transferred)
        else:
            self._samples.append((timestamp, max(last_bytes, transferred)))

        while (
            len(self._samples) > 1
            and timestamp - self._samples[1][0] >= self._window_seconds
        ):
            self._samples.popleft()

        elapsed = timestamp - self._started_at
        if transferred <= 0 or elapsed < self._min_elapsed:
            return None

        if timestamp - self._last_progress_at >= self._window_seconds:
            self._ema = None
            self._samples = deque([(timestamp, transferred)])
            return None

        oldest_time, oldest_bytes = self._samples[0]
        dt = timestamp - oldest_time
        if dt <= 0:
            return self._ema
        window_rate = max(0, transferred - oldest_bytes) / dt
        if not math.isfinite(window_rate):
            return self._ema

        if self._ema is None:
            if window_rate <= 0:
                return None
            self._ema = window_rate
        else:
            self._ema = (
                self._ema_alpha * window_rate + (1.0 - self._ema_alpha) * self._ema
            )
        return self._ema if math.isfinite(self._ema) and self._ema > 0 else None


def require_http_url(url: str, label: str = "download URL") -> None:
    """Reject URL schemes that should not be opened by HTTP download paths."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError(
            f"Unsupported {label} scheme '{parsed.scheme}' for {redact_urls(url)!r}"
        )


def require_download_url(url: str, label: str = "download URL") -> None:
    """Allow only supported network download URL schemes (HTTP, HTTPS, FTP)."""
    if _CONTROL_CHAR_RE.search(url):
        raise ValueError(f"Invalid {label}: control characters are not allowed.")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"http", "https", "ftp"}:
        raise ValueError(
            f"Unsupported {label} scheme '{parsed.scheme}' for {redact_urls(url)!r}"
        )


@dataclasses.dataclass(frozen=True)
class FtpTarget:
    """Validated passive FTP download target and canonical origin."""

    host: str
    port: int
    remote_path: str
    username: str | None
    password: str | None
    origin: str


def parse_ftp_url(url: str, *, allow_credentials: bool = True) -> FtpTarget:
    """Validate an FTP URL strictly to prevent command injection and origin drift.

    Shared by both ``downloads.py`` and ``job_rerun_plan.py`` so authority,
    port, and origin parsing match everywhere.
    """
    if _CONTROL_CHAR_RE.search(url):
        raise ValueError(
            "Invalid FTP download URL: control characters are not allowed."
        )
    if "?" in url or "#" in url:
        raise ValueError(
            "Invalid FTP download URL: query and fragment delimiters are not allowed."
        )
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "ftp":
        raise ValueError(
            f"Unsupported download URL scheme '{parsed.scheme}' for {redact_urls(url)!r}"
        )

    raw_netloc = parsed.netloc
    if "@" in raw_netloc:
        if not allow_credentials:
            raise ValueError("Invalid FTP download URL: credentials are not allowed.")
        userinfo, _, host_port = raw_netloc.rpartition("@")
        if "@" in userinfo:
            raise ValueError("Invalid FTP download URL: invalid credentials.")
    else:
        host_port = raw_netloc

    raw_user = parsed.username
    raw_pass = parsed.password
    if not allow_credentials and (raw_user is not None or raw_pass is not None):
        raise ValueError("Invalid FTP download URL: credentials are not allowed.")
    username = urllib.parse.unquote(raw_user) if raw_user is not None else None
    password = urllib.parse.unquote(raw_pass) if raw_pass is not None else None
    for piece in (raw_user, raw_pass, username, password):
        if piece is not None and _CONTROL_CHAR_RE.search(piece):
            raise ValueError("Invalid FTP download URL: invalid credentials.")

    hostname = (parsed.hostname or "").lower()
    if not hostname or "%" in hostname:
        raise ValueError("Invalid FTP download URL: missing or invalid host.")
    try:
        addr = ipaddress.ip_address(hostname)
    except ValueError:
        if len(hostname) > 253 or not _SAFE_HOSTNAME_RE.fullmatch(hostname):
            raise ValueError(
                "Invalid FTP download URL: missing or invalid host."
            ) from None
        canonical_host = hostname
        expected_raw_host = hostname
        connect_host = hostname
    else:
        if getattr(addr, "scope_id", None):
            raise ValueError(
                "Invalid FTP download URL: IPv6 scope IDs are not allowed."
            )
        canonical_host = (
            f"[{addr.compressed}]" if addr.version == 6 else addr.compressed
        )
        expected_raw_host = f"[{hostname}]" if addr.version == 6 else hostname
        connect_host = addr.compressed

    try:
        explicit_port = parsed.port
    except ValueError as exc:
        raise ValueError("Invalid FTP download URL: invalid port.") from exc
    if explicit_port is not None and not 1 <= explicit_port <= 65535:
        raise ValueError("Invalid FTP download URL: port out of range.")
    port_suffix = f":{explicit_port}" if explicit_port is not None else ""
    if host_port.lower() != f"{expected_raw_host}{port_suffix}":
        raise ValueError("Invalid FTP download URL: malformed authority or port.")

    raw_path = parsed.path
    remote_path = urllib.parse.unquote(raw_path)
    if (
        not remote_path
        or remote_path == "/"
        or _CONTROL_CHAR_RE.search(raw_path)
        or _CONTROL_CHAR_RE.search(remote_path)
    ):
        raise ValueError("Invalid FTP download URL: missing or invalid path.")

    return FtpTarget(
        host=connect_host,
        port=explicit_port if explicit_port is not None else 21,
        remote_path=remote_path,
        username=username,
        password=password,
        origin=f"ftp://{canonical_host}{port_suffix}",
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
            rate = (
                f", {format_transfer_rate(speed)}"
                if math.isfinite(speed) and speed > 0
                else ""
            )
            self.logger.info(
                "%s download progress: %d%% (%s / %s%s)",
                self.label,
                report_percent,
                format_bytes(downloaded),
                format_bytes(total_size),
                rate,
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
        rate = (
            f" ({format_transfer_rate(speed)})"
            if math.isfinite(speed) and speed > 0
            else ""
        )
        self.logger.info(
            "%s download progress: %s downloaded%s",
            self.label,
            format_bytes(downloaded),
            rate,
        )

    def report_complete(self, downloaded: int, total_size: int, speed: float) -> None:
        if total_size > 0:
            return
        rate = (
            f" ({format_transfer_rate(speed)})"
            if math.isfinite(speed) and speed > 0
            else ""
        )
        self.logger.info(
            "%s download complete: %s downloaded%s",
            self.label,
            format_bytes(downloaded),
            rate,
        )


def report_transfer(label: str, done: int, total: int, speed: float | None) -> None:
    from wgsextract_cli.core.operation_signals import report

    rate = (
        float(speed)
        if speed is not None and math.isfinite(speed) and speed > 0
        else None
    )
    report(
        "download",
        label,
        min(1.0, done / total) if total else None,
        step=f"download:{label}",
        bytes_done=done,
        bytes_total=total or None,
        eta_s=max(0, total - done) / rate if total and rate is not None else None,
        bytes_per_second=rate,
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
    rate_tracker = TransferRateTracker(
        initial_bytes=initial_size, started_at=start_time
    )
    default_progress = (
        PercentProgressLogger(progress_label) if progress_callback is None else None
    )
    last_report = start_time
    last_reported_bytes = bytes_downloaded
    last_reported_rate: float | None = None
    state_lock = threading.Lock()
    stop_watchdog = threading.Event()
    watchdog = None

    def _watch_stall() -> None:
        nonlocal last_reported_rate
        while not stop_watchdog.wait(STALL_CHECK_INTERVAL_SECONDS):
            with state_lock:
                if last_reported_rate is None:
                    continue
                stalled_rate = rate_tracker.update(bytes_downloaded)
                if stalled_rate is None:
                    last_reported_rate = None
                    report_transfer(progress_label, bytes_downloaded, total_size, None)

    report_transfer(progress_label, bytes_downloaded, total_size, None)
    if (
        execution_context.current().progress is not None
        and STALL_CHECK_INTERVAL_SECONDS > 0
    ):
        watchdog = context_thread(target=_watch_stall, daemon=True)
        watchdog.start()
    try:
        while True:
            if cancel_event and cancel_event.is_set():
                raise DownloadCancelled("Download cancelled by user.")

            chunk = response.read(chunk_size)
            if not chunk:
                break

            output.write(chunk)
            now = time.monotonic()
            with state_lock:
                bytes_downloaded += len(chunk)
                rate = rate_tracker.update(bytes_downloaded, now)
                speed = rate or 0.0
                more_expected = (
                    bytes_downloaded < total_size
                    if total_size > 0
                    else content_length == 0
                    or bytes_downloaded - initial_size < content_length
                )
                # Emit the first in-progress chunk immediately so a transfer that stalls
                # or cancels before 0.5 s does not remain reported at initial_size, and
                # emit as soon as the first smoothed transfer rate becomes available.
                if (
                    now - last_report >= 0.5
                    or (last_reported_bytes == initial_size and more_expected)
                    or (last_reported_rate is None and rate is not None)
                ):
                    report_transfer(progress_label, bytes_downloaded, total_size, rate)
                    last_report = now
                    last_reported_bytes = bytes_downloaded
                    last_reported_rate = rate
                current_bytes = bytes_downloaded

            if progress_callback is not None:
                progress_callback(current_bytes, total_size, speed)
            if default_progress is not None:
                default_progress(current_bytes, total_size, speed)
    finally:
        stop_watchdog.set()
        if watchdog is not None:
            watchdog.join()

    # http.client returns a short body without raising when the connection
    # closes early, so a cut-off download would otherwise look complete.
    received = bytes_downloaded - initial_size
    if content_length > 0 and received < content_length:
        raise DownloadIncomplete(
            f"{progress_label}: connection closed after {format_bytes(received)} "
            f"of {format_bytes(content_length)}"
        )
    rate = rate_tracker.update(bytes_downloaded)
    speed = rate or 0.0
    if last_reported_bytes != bytes_downloaded:
        report_transfer(progress_label, bytes_downloaded, total_size, rate)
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

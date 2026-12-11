"""HTTP admission, deadlines and cancellation for the comparison worker."""

from __future__ import annotations

import contextlib
import json
import logging
import math
import re
import subprocess
import sys
import threading
from collections import deque
from collections.abc import Sequence
from concurrent.futures import CancelledError, Future, InvalidStateError
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, cast

from wgsextract_cli.core.config import settings

from .http_request import read_json_body
from .request_validation import RequestError
from .transport import LibrarySuggestion

if TYPE_CHECKING:
    from .http_api import Handler

SUGGEST_PATH = "/v1/library/suggest"
_TIME_LIMIT = 12.0
_STOP_WAIT_SECONDS = 1.0
_STDERR_LOG_BYTES = 1024
_COMPARISON_ID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
)
_VALID_STATUSES = frozenset({"match", "ambiguous", "no_match", "insufficient_data"})
_VALID_REASONS = frozenset(
    {
        "unsupported_format",
        "panel_unavailable",
        "size_limit",
        "time_limit",
        "cancelled",
    }
)
_SUGGESTION_KEYS = frozenset({"status", "reason", "compared", "matches", "incomplete"})
_EVIDENCE_KEYS = frozenset(
    {
        "person_id",
        "confidence",
        "shared_sites",
        "chromosomes",
        "relatedness",
        "opposing_genotypes",
    }
)


def _stderr_summary(stderr: bytes) -> str:
    text = stderr[-_STDERR_LOG_BYTES:].decode("utf-8", errors="replace").strip()
    return text or "<empty>"


def _comparison_unavailable() -> RequestError:
    return RequestError(503, "comparison_unavailable", "The comparison did not finish.")


def _is_finite_number(value: object) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, int):
        try:
            float(value)
        except OverflowError:
            return False
        return True
    return False


def _is_valid_evidence(item: object) -> bool:
    if not isinstance(item, dict) or set(item) != _EVIDENCE_KEYS:
        return False
    confidence = item["confidence"]
    return (
        isinstance(item["person_id"], str)
        and isinstance(confidence, str)
        and confidence == "strong_similarity"
        and type(item["shared_sites"]) is int
        and type(item["chromosomes"]) is int
        and _is_finite_number(item["relatedness"])
        and type(item["opposing_genotypes"]) is int
    )


def _validate_report(response: bytes) -> LibrarySuggestion:
    try:
        report = json.loads(response.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        logging.warning("Library comparison worker produced invalid JSON: %s", error)
        raise _comparison_unavailable() from None
    if not isinstance(report, dict):
        logging.warning(
            "Library comparison worker returned non-object JSON (%s)",
            type(report).__name__,
        )
        raise _comparison_unavailable()
    if "error" in report:
        detail = report["error"]
        if (
            isinstance(detail, list)
            and len(detail) == 3
            and type(detail[0]) is int
            and 400 <= detail[0] <= 599
            and isinstance(detail[1], str)
            and detail[1]
            and isinstance(detail[2], str)
        ):
            raise RequestError(detail[0], detail[1], detail[2])
        logging.warning("Library comparison worker returned malformed error payload")
        raise _comparison_unavailable()
    if (
        set(report) != _SUGGESTION_KEYS
        or not isinstance(report["status"], str)
        or report["status"] not in _VALID_STATUSES
        or (
            report["reason"] is not None
            and (
                not isinstance(report["reason"], str)
                or report["reason"] not in _VALID_REASONS
            )
        )
        or type(report["compared"]) is not int
        or report["compared"] < 0
        or type(report["incomplete"]) is not bool
        or not isinstance(report["matches"], list)
        or not all(_is_valid_evidence(item) for item in report["matches"])
    ):
        logging.warning(
            "Library comparison worker returned an invalid suggestion report (keys=%s)",
            sorted(report),
        )
        raise _comparison_unavailable()
    return cast("LibrarySuggestion", report)


def _parse_report(response: bytes) -> LibrarySuggestion:
    try:
        return _validate_report(response)
    except (TypeError, ValueError, OverflowError, RecursionError) as error:
        logging.warning(
            "Library comparison worker returned an invalid suggestion report: %s",
            error,
        )
        raise _comparison_unavailable() from None


@dataclass
class _Comparison:
    id: str
    process: subprocess.Popen[bytes]
    outcome: Future[tuple[bytes, bytes]] = field(default_factory=Future)
    cancelled: bool = False
    thread: threading.Thread | None = None

    def exchange(self, payload: bytes) -> None:
        # Windows can block writing the request pipe before it starts a timed
        # read. Run the entire exchange off the deadline-enforcing thread.
        try:
            response, stderr = self.process.communicate(payload)
        except (OSError, ValueError) as error:
            with contextlib.suppress(InvalidStateError):
                self.outcome.set_exception(error)
        else:
            with contextlib.suppress(InvalidStateError):
                self.outcome.set_result((response, stderr))

    def stop(self, *, wait_seconds: float = 0.0) -> None:
        with contextlib.suppress(OSError):
            if self.process.poll() is None:
                self.process.kill()
        if wait_seconds > 0:
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                self.process.wait(timeout=wait_seconds)
            if self.thread is not None and self.thread.is_alive():
                self.thread.join(timeout=wait_seconds)


def _interrupted(reason: Literal["cancelled", "time_limit"]) -> LibrarySuggestion:
    return {
        "status": "insufficient_data",
        "reason": reason,
        "incomplete": True,
        "compared": 0,
        "matches": [],
    }


class ComparisonSlot:
    """Keep at most one comparison process alive, even if an I/O kill stalls."""

    def __init__(
        self,
        *,
        time_limit: float = _TIME_LIMIT,
        command: Sequence[str] | None = None,
    ) -> None:
        if not math.isfinite(time_limit) or time_limit <= 0:
            raise ValueError("Comparison time_limit must be positive.")
        self.time_limit = time_limit
        self._command = (
            tuple(command)
            if command is not None
            else (sys.executable, "-m", "wgsextract_cli.server.library_suggest")
        )
        self.lock = threading.Lock()
        self.active: _Comparison | None = None
        # Keep a bounded record so a cancel on a separate socket can arrive
        # before the POST (for example changing screens while it connects).
        self.cancelled: deque[str] = deque(maxlen=32)
        self.closing = False

    def close(self) -> None:
        with self.lock:
            self.closing = True
            if self.active is not None:
                self._cancel(self.active)

    @staticmethod
    def _cancel(active: _Comparison) -> None:
        active.cancelled = True
        active.outcome.cancel()
        active.stop()

    def cancel(self, comparison_id: str) -> None:
        with self.lock:
            if comparison_id not in self.cancelled:
                self.cancelled.append(comparison_id)
            if (active := self.active) is not None and active.id == comparison_id:
                self._cancel(active)

    def run(self, payload: bytes, comparison_id: str) -> LibrarySuggestion:
        with self.lock:
            if self.closing:
                raise RequestError(503, "stopping", "The server is stopping.")
            if comparison_id in self.cancelled:
                return _interrupted("cancelled")
            previous = self.active
            if previous is not None and (
                previous.process.poll() is None or not previous.outcome.done()
            ):
                raise RequestError(
                    503, "busy", "A library comparison is already running."
                )
            try:
                worker = subprocess.Popen(
                    list(self._command),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
            except OSError as error:
                raise RequestError(
                    503, "comparison_unavailable", "Could not start the comparison."
                ) from error
            active = self.active = _Comparison(comparison_id, worker)
            thread = threading.Thread(
                target=active.exchange, args=(payload,), daemon=True
            )
            active.thread = thread
            try:
                thread.start()
            except RuntimeError as error:
                active.stop(wait_seconds=_STOP_WAIT_SECONDS)
                active.outcome.cancel()
                raise RequestError(
                    503, "comparison_unavailable", "Could not start the comparison."
                ) from error
        try:
            try:
                response, stderr = active.outcome.result(timeout=self.time_limit)
            except TimeoutError:
                return _interrupted("time_limit")
            except (CancelledError, OSError, ValueError):
                if active.cancelled:
                    return _interrupted("cancelled")
                raise RequestError(
                    503, "comparison_unavailable", "The comparison did not finish."
                ) from None
            if active.cancelled:
                return _interrupted("cancelled")
            if worker.returncode != 0:
                logging.warning(
                    "Library comparison worker exited %s: %s",
                    worker.returncode,
                    _stderr_summary(stderr),
                )
                raise RequestError(
                    503, "comparison_unavailable", "The comparison did not finish."
                )
            return _parse_report(response)
        finally:
            active.stop(wait_seconds=_STOP_WAIT_SECONDS)


def _comparison_id(value: object) -> str:
    if not isinstance(value, str) or not _COMPARISON_ID.fullmatch(value):
        raise RequestError(400, "usage", "Choose a lowercase UUIDv4 comparison ID.")
    return value


def _require_loopback(http: Handler) -> None:
    if not http.server.loopback:
        raise RequestError(403, "loopback_required", "Genome comparison is local only.")


def suggest(http: Handler) -> None:
    from wgsextract_cli.core.somalier_resources import SITES

    _require_loopback(http)
    data = read_json_body(http)
    if (
        not isinstance(data, dict)
        or set(data) != {"root", "path", "id"}
        or any(
            not isinstance(value, str) or not 1 <= len(value) <= 4096
            for value in data.values()
        )
    ):
        raise RequestError(400, "usage", "Choose a genome file to compare.")
    comparison_id = _comparison_id(data["id"])
    server = http.server
    with server.wait_slot():
        reference = settings.get("reference_library")
        parameters = json.dumps(
            {
                "root": data["root"],
                "path": data["path"],
                "library_roots": [str(path) for path in server.guard.roots],
                "browse_roots": [str(path) for path in server.browse_guard.roots],
                "registry_path": str(server.library_registry.path),
                "reference": str(reference) if reference else None,
                "panels": [
                    {"build": build, "name": item.name, "sha256": item.sha256}
                    for (build, prefixed), item in SITES.items()
                    if prefixed
                ],
            }
        ).encode()
        http._send_json(200, server.comparison_slot.run(parameters, comparison_id))


def cancel_suggestion(http: Handler, query: dict[str, list[str]]) -> None:
    _require_loopback(http)
    values = query.get("id", [])
    if set(query) != {"id"} or len(values) != 1:
        raise RequestError(400, "usage", "Choose the comparison to cancel.")
    http.server.comparison_slot.cancel(_comparison_id(values[0]))
    http._send_json(200, {"ok": True})

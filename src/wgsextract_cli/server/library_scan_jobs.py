"""Retained library folder scans and background deep-scan lifecycle.

``POST /v1/library/scan`` with ``depth: "deep"`` starts one and answers 202
with its ``scan_id``; ``GET /v1/library/scan/{scan_id}`` reports progress and,
once it finishes, the plan; ``DELETE`` cancels it. A new deep scan cancels the
one before it, and waits for it to stop, so only one walks the disk at a
time. Scans run in this process and are not kept across restarts.

A finished plan stays here until it is imported (by ``scan_id``, with only
the user's decisions), discarded, replaced by a scan of the same depth,
or expired 30 minutes after completion.
"""

from __future__ import annotations

import logging
import secrets
import threading
from collections.abc import Callable
from dataclasses import dataclass
from time import monotonic
from typing import TYPE_CHECKING, Any, Literal

from wgsextract_cli.core.execution_context import context_thread
from wgsextract_cli.core.mygenomes.walk import (
    DEEP_LIMITS,
    FolderWalk,
    ScanCancelled,
    ScanProgress,
)

from .library_browse import require_local_library_edit
from .request_validation import RequestError

if TYPE_CHECKING:
    import re

    from .http_api import Handler

SCAN_PATH = "/v1/library/scan"
SCAN_ID = "[a-f0-9]{32}"
SCAN_STATUS_PATH = rf"{SCAN_PATH}/(?P<id>{SCAN_ID})"
PLAN_TTL_SECONDS = 30 * 60

DeepScanState = Literal["running", "done", "cancelled", "failed"]


@dataclass
class _DeepScan:
    """A deep scan. When it ends it lets go of its walk, and with it the
    paths the walk listed, keeping only the walk's last progress."""

    id: str
    version: str
    walk: FolderWalk | None
    cancel: threading.Event
    state: DeepScanState = "running"
    plan: dict[str, Any] | None = None
    expires_at: float | None = None
    error: dict[str, str] | None = None
    progress: ScanProgress | None = None

    def view(self) -> dict[str, Any]:
        progress = self.walk.progress() if self.walk is not None else self.progress
        shown: dict[str, Any] = {
            "scan_id": self.id,
            "state": self.state,
            "progress": progress,
        }
        if self.plan is not None:
            # Fingerprints authenticate the retained paths, not client decisions.
            shown["plan"] = _public_plan(self.plan)
        if self.error is not None:
            shown["error"] = self.error
        return shown


def _public_plan(plan: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in plan.items() if k != "fingerprints"}


@dataclass(frozen=True)
class _QuickScan:
    id: str
    version: str
    plan: dict[str, Any]
    progress: ScanProgress
    expires_at: float


class LibraryScans:
    """One retained quick plan, independent of the current deep scan."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._quick: _QuickScan | None = None
        self._scan: _DeepScan | None = None
        self._worker: threading.Thread | None = None
        self._closing = False

    def _expire_plans_locked(self) -> None:
        now = monotonic()
        if self._quick is not None and self._quick.expires_at <= now:
            self._quick = None
        if (
            self._scan is not None
            and self._scan.expires_at is not None
            and self._scan.expires_at <= now
        ):
            self._scan = None

    def retain_quick(
        self, plan: dict[str, Any], progress: ScanProgress, *, version: str
    ) -> dict[str, Any]:
        with self._lock:
            if self._closing:
                raise RequestError(503, "stopping", "The server is stopping.")
            self._expire_plans_locked()
            scan = _QuickScan(
                secrets.token_hex(16),
                version,
                plan,
                progress,
                monotonic() + PLAN_TTL_SECONDS,
            )
            self._quick = scan
        return {"scan_id": scan.id, **_public_plan(plan)}

    def start(
        self, run: Callable[[FolderWalk], dict[str, Any]], *, version: str
    ) -> dict[str, Any]:
        """Start ``run`` with a deep walk in a background thread, cancelling
        the deep scan before it."""
        cancel = threading.Event()
        walk = FolderWalk(DEEP_LIMITS, cancel=cancel)
        scan = _DeepScan(secrets.token_hex(16), version, walk, cancel)
        with self._lock:
            if self._closing:
                raise RequestError(503, "stopping", "The server is stopping.")
            self._expire_plans_locked()
            if self._scan is not None:
                self._scan.cancel.set()
            self._scan = scan
            worker = context_thread(
                target=self._run,
                args=(scan, walk, run, self._worker),
                name="library-deep-scan",
                daemon=True,
            )
            self._worker = worker
            worker.start()
            return scan.view()

    def _run(
        self,
        scan: _DeepScan,
        walk: FolderWalk,
        run: Callable[[FolderWalk], dict[str, Any]],
        previous: threading.Thread | None,
    ) -> None:
        try:
            if previous is not None:
                previous.join()  # cancelled, it stops at its next check
            walk.check_cancel()
            plan = run(walk)
        except ScanCancelled:
            outcome: tuple[DeepScanState, Any] = ("cancelled", None)
        except RequestError as error:
            outcome = ("failed", {"code": error.code, "message": str(error)})
        except Exception:
            logging.exception("Deep library scan failed")
            outcome = ("failed", {"code": "internal", "message": "The scan failed."})
        else:
            outcome = ("done", plan)
        with self._lock:
            # A cancel that came as the scan finished still cancels it.
            if outcome[0] == "done" and scan.cancel.is_set():
                outcome = ("cancelled", None)
            scan.state = outcome[0]
            scan.progress = walk.progress()
            scan.walk = None
            if scan.state == "done":
                scan.plan = outcome[1]
                scan.expires_at = monotonic() + PLAN_TTL_SECONDS
            elif scan.state == "failed":
                scan.error = outcome[1]

    def _find(self, scan_id: str) -> _DeepScan:
        if self._scan is None or self._scan.id != scan_id:
            raise RequestError(
                404, "not_found", "That folder scan is no longer available."
            )
        return self._scan

    def status(self, scan_id: str) -> dict[str, Any]:
        with self._lock:
            self._expire_plans_locked()
            return self._find(scan_id).view()

    def cancel(self, scan_id: str) -> dict[str, Any]:
        """Cancel a running scan, or discard a finished one's plan."""
        with self._lock:
            self._expire_plans_locked()
            if self._quick is not None and self._quick.id == scan_id:
                progress = self._quick.progress
                self._quick = None
                return {"scan_id": scan_id, "state": "cancelled", "progress": progress}
            scan = self._find(scan_id)
            scan.cancel.set()
            if scan.state == "done":
                scan.state = "cancelled"
                scan.plan = None
            return scan.view()

    def plan(self, scan_id: str) -> tuple[str, dict[str, Any]]:
        """A finished scan's starting library version and plan, for an import."""
        with self._lock:
            self._expire_plans_locked()
            if self._quick is not None and self._quick.id == scan_id:
                return self._quick.version, self._quick.plan
            scan = self._find(scan_id)
            if scan.state != "done" or scan.plan is None:
                raise RequestError(
                    409, "conflict", "That folder scan has no plan to import."
                )
            return scan.version, scan.plan

    def release(self, scan_id: str) -> None:
        """Forget a finished scan once its plan is imported."""
        with self._lock:
            self._expire_plans_locked()
            if self._quick is not None and self._quick.id == scan_id:
                self._quick = None
            elif self._scan is not None and self._scan.id == scan_id:
                self._scan = None

    def close(self) -> None:
        with self._lock:
            self._closing = True
            self._quick = None
            if self._scan is not None:
                self._scan.cancel.set()


def _require_local(http: Handler, query: dict[str, list[str]]) -> None:
    require_local_library_edit(
        http,
        query,
        subject="Folder scans",
        query_message="Folder scans do not accept query parameters.",
    )


def deep_scan_status(
    http: Handler, match: re.Match[str], query: dict[str, list[str]]
) -> None:
    _require_local(http, query)
    http._send_json(200, http.server.library_scans.status(match["id"]))


def cancel_folder_scan(
    http: Handler, match: re.Match[str], query: dict[str, list[str]]
) -> None:
    _require_local(http, query)
    http._send_json(200, http.server.library_scans.cancel(match["id"]))


def library_scan_openapi(
    response: Callable[[str, str], dict[str, Any]],
    errors: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    scan_id = {
        "name": "id",
        "in": "path",
        "required": True,
        "schema": {"type": "string", "pattern": f"^{SCAN_ID}$"},
    }
    return {
        SCAN_PATH: {
            "post": {
                "operationId": "scan_library_folder",
                "summary": "Scan a local folder into proposed people and file "
                "origins; a deep scan runs in the background",
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "$ref": "#/components/schemas/LibraryScanRequest"
                            }
                        }
                    },
                },
                "responses": {
                    "200": response(
                        "A quick scan's ID, proposed entries and file origins",
                        "LibraryQuickScan",
                    ),
                    "202": response("The deep scan started", "LibraryDeepScan"),
                    **errors(400, 401, 403, 404, 409, 411, 413, 415, 503),
                },
            }
        },
        f"{SCAN_PATH}/{{id}}": {
            "get": {
                "operationId": "get_library_deep_scan",
                "summary": "A deep folder scan's progress and, once done, its plan",
                "parameters": [scan_id],
                "responses": {
                    "200": response("The deep scan", "LibraryDeepScan"),
                    **errors(400, 401, 403, 404),
                },
            },
            "delete": {
                "operationId": "cancel_library_folder_scan",
                "summary": "Cancel a deep scan or discard a retained scan plan",
                "parameters": [scan_id],
                "responses": {
                    "200": response("The scan after cancellation", "LibraryDeepScan"),
                    **errors(400, 401, 403, 404),
                },
            },
        },
    }

"""Record consent-sensitive accesses in a real server worker process."""

import json
import sys
import threading
from collections.abc import Iterable
from contextlib import nullcontext
from pathlib import Path
from typing import Any, TextIO, cast
from urllib.parse import urlsplit

import pytest

from tests.consent_disclosure import ConsentAccess, record_consent_access


def audited_worker() -> list[str]:
    """Run the real worker while asserting consent disclosure on every job."""
    return [
        sys.executable,
        "-c",
        "from tests.consent_worker import run_audited_worker\n"
        "raise SystemExit(run_audited_worker())",
    ]


def _disclosed_url_origins(request: dict[str, Any]) -> set[str]:
    op_name = request.get("op")
    raw_params = request.get("params")
    if not isinstance(op_name, str) or not isinstance(raw_params, dict):
        return set()
    from wgsextract_cli.server.download_jobs import is_download

    approved = request.get("approved_download_plan")
    if not approved and not is_download(op_name, raw_params):
        return set()
    from wgsextract_cli.api._runtime import scoped_config
    from wgsextract_cli.core.errors import WGSExtractError
    from wgsextract_cli.server.job_rerun_plan import public_download_plan
    from wgsextract_cli.server.operation_specs import find_spec as find
    from wgsextract_cli.server.path_guard import (
        PathGuard,
        RequestError,
        params_from_json,
    )

    config_path = request.get("config")
    config_ctx = (
        scoped_config(config_path)
        if isinstance(config_path, (str, Path)) and config_path
        else nullcontext()
    )
    allowed = request.get("allowed") or ()
    allowed_files = tuple(request.get("allowed_files") or ())
    try:
        with config_ctx:
            op = find(op_name)
            params = params_from_json(op, raw_params)
            plan = public_download_plan(params, PathGuard(allowed, files=allowed_files))
    except (RequestError, WGSExtractError):
        return set()
    if approved and plan["plan"] != approved:
        return set()
    return {origin.lower() for origin in plan["origins"]}


def _assert_worker_request_disclosed(
    request: dict[str, Any],
    access: ConsentAccess,
    *,
    disclosed_origins: Iterable[str] | None = None,
    approved_online_only: Iterable[str] | None = None,
    op_name: Any = None,
) -> None:
    from wgsextract_cli.server.online_only_approval import approval_path_key

    raw_approved = (
        request.get("approved_online_only") or ()
        if approved_online_only is None
        else approved_online_only
    )
    approved_keys = {approval_path_key(item) for item in raw_approved}
    extra_paths = sorted(
        str(path)
        for path in access.opened_paths
        if approval_path_key(path) not in approved_keys
    )
    extra_urls: list[str] = []
    if access.fetched_urls:
        allowed_origins = (
            _disclosed_url_origins(request)
            if disclosed_origins is None
            else {origin.lower() for origin in disclosed_origins}
        )
        for url in sorted(access.fetched_urls):
            parts = urlsplit(url)
            origin = f"{parts.scheme.lower()}://{parts.netloc.lower()}"
            if origin not in allowed_origins:
                extra_urls.append(url)
    reported_op = request.get("op") if op_name is None else op_name
    assert not (extra_paths or extra_urls), (
        f"Undisclosed worker access in {reported_op!r}: "
        f"paths={extra_paths}, urls={extra_urls}"
    )


def _is_result_event(line: str) -> bool:
    try:
        message = json.loads(line)
    except ValueError:
        return False
    return isinstance(message, dict) and message.get("event") == "result"


class _WithholdingResultStream:
    """Forward non-terminal worker events live and hold terminal ``result`` lines."""

    def __init__(self, out: Any) -> None:
        self._out = out
        self._lock = threading.Lock()
        self._partial = ""
        self._held: list[str] = []

    def write(self, text: str) -> int:
        with self._lock:
            self._partial += text
            lines = self._partial.splitlines(keepends=True)
            if lines and not lines[-1].endswith("\n"):
                self._partial = lines.pop()
            else:
                self._partial = ""
            for line in lines:
                if _is_result_event(line):
                    self._held.append(line)
                else:
                    self._out.write(line)
        return len(text)

    def flush(self) -> None:
        with self._lock:
            self._out.flush()

    def release(self) -> None:
        with self._lock:
            if self._partial:
                self._out.write(self._partial)
                self._partial = ""
            for line in self._held:
                self._out.write(line)
            self._held.clear()
            self._out.flush()


def run_audited_worker() -> int:
    """Execute ``server.worker.main()`` enforcing consent disclosure."""
    from wgsextract_cli.server import worker as server_worker

    orig_run = server_worker._run

    def _audited_run(request: dict[str, Any], control_in: Any, out: Any) -> int:
        op_name = request.get("op")
        approved_keys = frozenset(request.get("approved_online_only") or ())
        disclosed_origins = frozenset(_disclosed_url_origins(request))
        buffered = _WithholdingResultStream(out)
        with record_consent_access() as access:
            try:
                code = orig_run(request, control_in, cast(TextIO, buffered))
            except BaseException:
                _assert_worker_request_disclosed(
                    request,
                    access,
                    disclosed_origins=disclosed_origins,
                    approved_online_only=approved_keys,
                    op_name=op_name,
                )
                raise
            _assert_worker_request_disclosed(
                request,
                access,
                disclosed_origins=disclosed_origins,
                approved_online_only=approved_keys,
                op_name=op_name,
            )
        buffered.release()
        return code

    server_worker._run = _audited_run
    try:
        return int(server_worker.main())
    finally:
        server_worker._run = orig_run


def recorded_worker(
    trace: Path,
    setup: str = "",
    *,
    online_only: Iterable[Path] = (),
    deletion_roots: Iterable[Path] = (),
) -> list[str]:
    """Run the real worker with simulated online-only files and optional fixture setup."""
    return [
        sys.executable,
        "-c",
        f"{setup}\n"
        "from tests.consent_worker import _run_recorded_worker\n"
        f"raise SystemExit(_run_recorded_worker({str(trace)!r}, "
        f"{list(map(str, online_only))!r}, {list(map(str, deletion_roots))!r}))",
    ]


def _run_recorded_worker(
    trace: str, online_only: list[str], deletion_roots: list[str]
) -> int:
    from wgsextract_cli.server.worker import main

    with (
        pytest.MonkeyPatch.context() as cloud,
        record_consent_access(deletion_roots=map(Path, deletion_roots)) as access,
    ):
        if online_only:
            from tests.online_only_helpers import (
                _CLOUD_REPARSE_TAG,
                _cloud_stat_key,
                _patch_cloud_stats,
            )
            from wgsextract_cli.core.paths import FILE_ATTRIBUTE_OFFLINE

            _patch_cloud_stats(
                cloud,
                {
                    _cloud_stat_key(Path(path).stat()): (
                        FILE_ATTRIBUTE_OFFLINE,
                        _CLOUD_REPARSE_TAG,
                    )
                    for path in online_only
                },
            )
        try:
            return main()
        finally:
            Path(trace).write_text(
                json.dumps(
                    {
                        "paths": sorted(map(str, access.opened_paths)),
                        "urls": sorted(access.fetched_urls),
                        "deletions": sorted(map(str, access.deleted_paths)),
                    }
                ),
                encoding="utf-8",
            )


def read_worker_access(trace: Path) -> ConsentAccess:
    observed = json.loads(trace.read_text(encoding="utf-8"))
    return ConsentAccess(
        opened_paths=set(map(Path, observed["paths"])),
        fetched_urls=set(observed["urls"]),
        deleted_paths=set(map(Path, observed["deletions"])),
    )

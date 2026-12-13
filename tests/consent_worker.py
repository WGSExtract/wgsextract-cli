"""Record consent-sensitive accesses in a real server worker process."""

import json
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any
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


def _assert_worker_request_disclosed(
    request: dict[str, Any], access: ConsentAccess
) -> None:
    from wgsextract_cli.server.online_only_approval import approval_path_key

    approved_keys = set(request.get("approved_online_only") or ())
    extra_paths = sorted(
        str(path)
        for path in access.opened_paths
        if approval_path_key(path) not in approved_keys
    )
    extra_urls: list[str] = []
    if request.get("approved_download_plan") and access.fetched_urls:
        from wgsextract_cli.server.job_rerun_plan import public_download_plan
        from wgsextract_cli.server.operations import (
            PathGuard,
            find,
            params_from_json,
        )

        op = find(request["op"])
        params = params_from_json(op, request["params"])
        allowed = request.get("allowed") or ()
        allowed_files = tuple(request.get("allowed_files") or ())
        plan = public_download_plan(params, PathGuard(allowed, files=allowed_files))
        allowed_origins = set(plan["origins"])
        for url in sorted(access.fetched_urls):
            parts = urlsplit(url)
            if f"{parts.scheme}://{parts.netloc}" not in allowed_origins:
                extra_urls.append(url)
    assert not (extra_paths or extra_urls), (
        f"Undisclosed worker access in {request.get('op')!r}: "
        f"paths={extra_paths}, urls={extra_urls}"
    )


def run_audited_worker() -> int:
    """Execute ``server.worker.main()`` enforcing consent disclosure."""
    from wgsextract_cli.server import worker as server_worker

    orig_run = server_worker._run

    def _audited_run(request: dict[str, Any], control_in: Any, out: Any) -> int:
        with record_consent_access() as access:
            try:
                return orig_run(request, control_in, out)
            finally:
                _assert_worker_request_disclosed(request, access)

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
            from tests.test_online_only_files import (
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

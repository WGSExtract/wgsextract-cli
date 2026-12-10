"""Record consent-sensitive accesses in a real server worker process."""

import json
import sys
from collections.abc import Iterable
from pathlib import Path

import pytest

from tests.consent_disclosure import ConsentAccess, record_consent_access


def recorded_worker(
    trace: Path, setup: str = "", *, online_only: Iterable[Path]
) -> list[str]:
    """Run the real worker with simulated online-only files and optional fixture setup."""
    return [
        sys.executable,
        "-c",
        f"{setup}\n"
        "from tests.consent_worker import _run_recorded_worker\n"
        f"raise SystemExit(_run_recorded_worker({str(trace)!r}, "
        f"{list(map(str, online_only))!r}))",
    ]


def _run_recorded_worker(trace: str, online_only: list[str]) -> int:
    from tests.test_online_only_files import (
        _CLOUD_REPARSE_TAG,
        _cloud_stat_key,
        _patch_cloud_stats,
    )
    from wgsextract_cli.core.paths import FILE_ATTRIBUTE_OFFLINE
    from wgsextract_cli.server.worker import main

    with pytest.MonkeyPatch.context() as cloud, record_consent_access() as access:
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
                    }
                ),
                encoding="utf-8",
            )


def read_worker_access(trace: Path) -> ConsentAccess:
    observed = json.loads(trace.read_text(encoding="utf-8"))
    return ConsentAccess(set(map(Path, observed["paths"])), set(observed["urls"]))

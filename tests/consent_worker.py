"""Record consent-sensitive accesses in a real server worker process."""

import json
import sys
from collections.abc import Iterable
from pathlib import Path

import pytest

from tests.consent_disclosure import ConsentAccess, record_consent_access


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

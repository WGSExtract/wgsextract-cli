"""Run and check reviewed public downloads in a real worker process."""

import json
import sys
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import urlsplit

from tests.consent_disclosure import ConsentAccess, record_consent_access


def recorded_download_worker(trace: Path, setup: str) -> list[str]:
    """Run the real worker after setting up a synthetic download source."""
    return [
        sys.executable,
        "-c",
        f"{setup}\n"
        "from tests.consent_downloads import _run_recorded_download_worker\n"
        f"raise SystemExit(_run_recorded_download_worker({str(trace)!r}))",
    ]


def _run_recorded_download_worker(trace: str) -> int:
    from wgsextract_cli.server.worker import main

    with record_consent_access() as access:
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


def assert_reviewed_download(
    trace: Path, *, origins: Iterable[str], fixture_urls: Iterable[str]
) -> None:
    """Check the public review's origins and, separately, exact fixture URLs.

    The review presents origins, file names and folders, not exact targets.
    The fixture supplies the expected URLs independently of worker execution.
    Public-download consent never authorizes online-only input opens.
    """
    observed = json.loads(trace.read_text(encoding="utf-8"))
    access = ConsentAccess(set(map(Path, observed["paths"])), set(observed["urls"]))
    access.assert_disclosed(urls=fixture_urls)
    assert access.fetched_urls, "The worker never exercised a download"
    allowed_origins = set(origins)
    for url in access.fetched_urls:
        parts = urlsplit(url)
        assert f"{parts.scheme}://{parts.netloc}" in allowed_origins, url

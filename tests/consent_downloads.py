"""Check a real worker's public transfer against independent review evidence."""

from collections.abc import Iterable
from pathlib import Path
from urllib.parse import urlsplit

from tests.consent_worker import read_worker_access


def assert_reviewed_download(
    trace: Path, *, origins: Iterable[str], fixture_urls: Iterable[str]
) -> None:
    """Check the public review's origins and, separately, exact fixture URLs.

    The review presents origins, file names and folders, not exact targets.
    The fixture supplies the expected URLs independently of worker execution.
    Public-download consent never authorizes online-only input opens.
    """
    access = read_worker_access(trace)
    access.assert_disclosed(urls=fixture_urls)
    assert access.fetched_urls, "The worker never exercised a download"
    allowed_origins = set(origins)
    for url in access.fetched_urls:
        parts = urlsplit(url)
        assert f"{parts.scheme}://{parts.netloc}" in allowed_origins, url

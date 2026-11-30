"""Streaming checksums and pinned source-cache reads for maintainer scripts."""

from __future__ import annotations

import hashlib
import urllib.request
from pathlib import Path


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def fetch_pinned(url: str, sha256: str, cache: Path, *, download: bool = True) -> Path:
    """Verify cached bytes too; a bad pin is an error, not a redownload."""
    path = cache / url.rsplit("/", 1)[1]
    if not path.exists():
        if not download:
            raise SystemExit(
                f"{path} is missing; rerun with --download to fetch {url}."
            )
        print(f"downloading {url}")
        partial = path.with_suffix(path.suffix + ".part")
        urllib.request.urlretrieve(url, partial)
        partial.rename(path)
    digest = sha256_file(path)
    if digest != sha256:
        raise SystemExit(f"{path}: sha256 {digest}, expected {sha256}")
    return path

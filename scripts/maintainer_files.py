"""Streaming checksums and pinned source-cache reads for maintainer scripts."""

from __future__ import annotations

import hashlib
import shutil
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from wgsextract_cli.core.liftover_chains import ChainSource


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
        try:
            with (
                urllib.request.urlopen(url, timeout=60) as response,
                partial.open("wb") as out,
            ):
                shutil.copyfileobj(response, out)
            digest = sha256_file(partial)
            if digest != sha256:
                raise SystemExit(f"{path}: sha256 {digest}, expected {sha256}")
            partial.rename(path)
        finally:
            partial.unlink(missing_ok=True)
    digest = sha256_file(path)
    if digest != sha256:
        raise SystemExit(f"{path}: sha256 {digest}, expected {sha256}")
    return path


def bootstrap_chain(folder: Path, source: ChainSource) -> Path:
    """``source``, a liftOver chain reference bootstrap v1 ships, from
    ``folder`` (a reference library, or any folder holding its chains),
    checked against the SHA-256 in ``core/liftover_chains.py``."""
    path = folder / source.name
    if not path.is_file():
        raise SystemExit(
            f"{path} is missing; install reference bootstrap v1 there "
            "('wgsextract data get bootstrap') or pass a folder holding its chains."
        )
    if (digest := sha256_file(path)) != source.sha256:
        raise SystemExit(f"{path}: sha256 {digest}, expected {source.sha256}")
    return path

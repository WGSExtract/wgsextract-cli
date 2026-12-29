"""Verify staged download bytes without naming scratch files in diagnostics."""

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import BinaryIO

from wgsextract_cli.core.online_only import reference_read
from wgsextract_cli.core.paths import dataless_read_refused

from .download_manifest import cached_file_sha256, stream_digest

_filename: ContextVar[str | None] = ContextVar(
    "download_checksum_filename", default=None
)


@contextmanager
def checksum_filename(filename: str) -> Iterator[None]:
    """Supply the destination name for a staged cache-restore verifier."""
    token = _filename.set(filename)
    try:
        yield
    finally:
        _filename.reset(token)


def verify_sha256(
    path: str,
    expected_sha256: str | None,
    *,
    repair: Callable[[str], bool] | None = None,
    filename: str | None = None,
    opened: BinaryIO | None = None,
) -> bool:
    """Whether ``path``, or the file ``opened`` from it, has ``expected_sha256``.

    Path checks share the guarded digest cache. An open staging file is always
    read in full: publication verifies that held file, not its current pathname.
    """
    filename = filename or _filename.get() or Path(path).name
    if not expected_sha256:
        logging.error("No expected SHA-256 for %s.", filename)
        return False

    try:
        if opened is None:
            actual_sha256 = cached_file_sha256(Path(path), None)
        else:
            with reference_read(Path(path)):
                actual_sha256, _ = stream_digest(opened, name=filename)
    except OSError as e:
        if dataless_read_refused(e):
            raise
        logging.error(
            "Could not verify the checksum of %s: %s", filename, e.strerror or str(e)
        )
        return False

    if actual_sha256 == expected_sha256.lower():
        logging.info(f"Verified SHA-256 of {filename}: {actual_sha256}")
        return True
    if repair is not None and repair(expected_sha256.lower()):
        logging.info("Verified SHA-256 of repaired %s: %s", filename, expected_sha256)
        return True

    logging.error("Downloaded file checksum mismatch for %s.", filename)
    logging.error(f"Expected SHA256: {expected_sha256.lower()}")
    logging.error(f"Actual SHA256:   {actual_sha256}")
    if opened is not None:
        # Windows can't remove a file open without delete sharing.
        opened.close()
    try:
        Path(path).unlink()
    except OSError:
        pass
    return False

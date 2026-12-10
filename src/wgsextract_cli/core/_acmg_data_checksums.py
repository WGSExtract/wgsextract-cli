"""Published checksum formats used by the ACMG data builder."""

import hashlib
from pathlib import Path

from wgsextract_cli.core.online_only import reference_read


def bsd_sum(path: Path) -> tuple[int, int]:
    """``sum``'s default (BSD) checksum and 1 KB block count, which Ensembl's
    CHECKSUMS files give."""
    checksum = size = 0
    with reference_read(path), path.open("rb") as f:
        while chunk := f.read(1 << 20):
            size += len(chunk)
            for byte in chunk:
                checksum = (((checksum >> 1) | ((checksum & 1) << 15)) + byte) & 0xFFFF
    return checksum, -(-size // 1024)


def digests(path: Path) -> tuple[str, str]:
    """(SHA-256, MD5) of a file, read once."""
    sha, md5 = hashlib.sha256(), hashlib.md5(usedforsecurity=False)
    with reference_read(path), path.open("rb") as f:
        while chunk := f.read(8 << 20):
            sha.update(chunk)
            md5.update(chunk)
    return sha.hexdigest(), md5.hexdigest()

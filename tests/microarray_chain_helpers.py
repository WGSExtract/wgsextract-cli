"""Small local chain fixtures for microarray conversion tests."""

import gzip
from pathlib import Path


def chain_text(*blocks: tuple[str, int, str, str, int, int]) -> str:
    """UCSC blocks: source chromosome/start, target chromosome/strand/start, length."""
    size = 1_000_000
    return "".join(
        f"chain 1000 {chrom} {size} + {start} {start + length} "
        f"{target} {size} {strand} {target_start} {target_start + length} {number}\n"
        f"{length}\n\n"
        for number, (chrom, start, target, strand, target_start, length) in enumerate(
            blocks, 1
        )
    )


def write_chain(directory: Path, name: str, text: str) -> None:
    """Write the fixture in the local chain lookup layout."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_bytes(gzip.compress(text.encode("utf-8")))

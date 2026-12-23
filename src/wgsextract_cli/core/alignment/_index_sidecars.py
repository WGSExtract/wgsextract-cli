"""Pure alignment format detection and index sidecar path helpers."""

from __future__ import annotations

import gzip
import stat
import zlib
from os import fspath
from pathlib import Path
from typing import Literal

from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.paths import PathInput, append_suffix, same_path

AlignmentFormat = Literal["bam", "cram"]


def alignment_format(file: Path) -> AlignmentFormat | None:
    if not file.is_file():
        return None
    try:
        with file.open("rb") as stream:
            magic = stream.read(4)
        if magic == b"CRAM":
            return "cram"
        if magic.startswith(b"\x1f\x8b"):
            with gzip.open(file, "rb") as stream:
                magic = stream.read(4)
        if magic == b"BAM\x01":
            return "bam"
    except (OSError, EOFError, zlib.error):
        pass  # The alignment tool reports unreadable inputs.
    return None


def written_index(path: PathInput, *, fmt: str | None = None) -> str:
    """The index ``--write-index`` writes beside a BAM or CRAM: x.bam.bai or
    x.cram.crai. Unnamed, samtools would write a CSI for BAM, which htsjdk
    tools such as GATK can't read."""
    file = fspath(path)
    cram = fmt == "cram" if fmt else file.lower().endswith(".cram")
    return file + (".crai" if cram else ".bai")


def alignment_sidecars(
    path: PathInput,
    *,
    fmt: AlignmentFormat | None = None,
    unknown_format: bool = False,
) -> tuple[Path, ...]:
    file = Path(path)
    if not file.name:
        return ()
    fallback = (".csi", ".bai", ".crai") if unknown_format else ()
    suffixes = {".bam": (".csi", ".bai"), ".cram": (".crai",)}.get(
        f".{fmt}" if fmt else file.suffix.lower(), fallback
    )
    return tuple(
        dict.fromkeys(
            index
            for suffix in suffixes
            for index in (append_suffix(file, suffix), file.with_suffix(suffix))
            if index != file
        )
    )


def retired_alignment_indexes(
    final: Path,
    *,
    fmt: AlignmentFormat | None = None,
    unknown_format: bool = False,
) -> tuple[Path, ...]:
    indexes = alignment_sidecars(final, fmt=fmt, unknown_format=unknown_format)
    for index in indexes:
        try:
            mode = index.lstat().st_mode
        except FileNotFoundError:
            continue
        if not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
            raise WGSExtractError(
                f"Cannot replace {index}: not a regular file or symlink"
            )
    owners = {
        ".bai": (".bam",),
        ".crai": (".cram",),
        ".csi": (".bam", ".gz", ".bgz", ".bcf"),
    }
    for extension, suffixes in owners.items():
        short = final.with_suffix(extension)
        if short not in indexes or not (short.exists() or short.is_symlink()):
            continue
        for suffix in suffixes:
            sibling = final.with_suffix(suffix)
            if sibling == final or not sibling.is_file():
                continue
            if sibling.name.casefold() == final.name.casefold() and same_path(
                sibling, final
            ):
                continue
            raise WGSExtractError(
                f"Cannot replace {final}: {sibling.name} may share {short}."
            )
    return indexes

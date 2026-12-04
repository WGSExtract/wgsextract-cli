"""Bounded facts shared by Library inventory, preflight and safe VCF copying."""

import os
import re
import zlib
from pathlib import Path
from typing import NamedTuple

from .artifact_facts import HeaderLimit, _text_header

COPY_BYTES = 16 << 20
HEADER_BYTES = 16 << 20
_COLUMNS = ["#CHROM", "POS", "ID", "REF", "ALT", "QUAL", "FILTER", "INFO"]


class VcfHeader(NamedTuple):
    text: str | None = None
    plain: bool = False
    problem: str | None = None


def probe_vcf_header(path: Path) -> VcfHeader:
    try:
        with path.open("rb") as stream:
            magic = stream.read(2)
        if not magic:
            return VcfHeader(problem="This file is empty (0 bytes).")
        header = _text_header(path, HEADER_BYTES)
    except HeaderLimit:
        return VcfHeader(problem="The VCF header exceeds the 16 MiB inspection limit.")
    except (OSError, EOFError, ValueError, zlib.error):
        return VcfHeader(
            problem="The VCF header could not be read. Check the original file."
        )
    lines = header.splitlines() if header else []
    if (
        not lines
        or not re.fullmatch(r"##fileformat=VCFv[0-9]+\.[0-9]+", lines[0])
        or not lines[-1].startswith("#CHROM\t")
    ):
        return VcfHeader(
            problem="This isn't a complete VCF: it has no header line (##fileformat / #CHROM). It may be an excerpt."
        )
    columns = lines[-1].split("\t")
    if columns[:8] != _COLUMNS or (
        len(columns) > 8
        and (len(columns) < 10 or columns[8] != "FORMAT" or not all(columns[9:]))
    ):
        return VcfHeader(problem="The VCF header has an invalid column list.")
    return VcfHeader(header, magic != b"\x1f\x8b")


def copy_destination(path: Path) -> Path:
    return path.with_name(path.name + ".gz")


def copy_companions(destination: Path) -> tuple[Path, ...]:
    return tuple(
        candidate
        for ext in (".tbi", ".csi")
        for candidate in (
            destination.with_name(destination.name + ext),
            destination.with_suffix(ext),
        )
    )


def copy_conflict(destination: Path) -> str | None:
    if os.path.lexists(destination):
        return "A compressed file with this name already exists. It won't be replaced."
    if any(os.path.lexists(candidate) for candidate in copy_companions(destination)):
        return (
            "An existing index uses the compressed copy's name. It won't be replaced."
        )
    return None

"""Bounded facts shared by Library inventory, preflight and safe VCF copying."""

import gzip
import os
import re
import zlib
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

from .artifact_facts import HeaderLimit, _gzip_reader, _text_header
from .paths import file_generation
from .variant_integrity import VariantProblem

COPY_BYTES = 16 << 20
HEADER_BYTES = 16 << 20
COPY_SUFFIXES = (".vcf", ".vcf.gz", ".vcf.bgz")
UNSORTED_VCF = "This VCF isn't sorted by position within contiguous contig blocks. Sort it before making an indexed copy."
_COLUMNS = ["#CHROM", "POS", "ID", "REF", "ALT", "QUAL", "FILTER", "INFO"]
_GZIP_UNVERIFIED = VariantProblem(
    "variant_not_indexable",
    "The gzip stream's integrity could not be verified by the bounded repair check.",
)
GZIP_CHECK_DEFERRED = VariantProblem(
    "variant_not_indexable",
    "This gzip VCF can be checked and converted to BGZF in a job.",
)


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
    for suffix in COPY_SUFFIXES[1:]:
        if path.name.lower().endswith(suffix):
            return path.with_name(f"{path.name[: -len(suffix)]}_bgzf.vcf.gz")
    return path.with_name(path.name + ".gz")


def gzip_copy_problem(
    path: Path, stamp: tuple[int, ...] | None = None
) -> VariantProblem | None:
    """Offer a BGZF copy only after verifying an ordinary gzip stream."""
    try:
        generation = stamp if stamp is not None else file_generation(path)
        problem = _gzip_copy_problem(path, generation)
        return problem if file_generation(path) == generation else _GZIP_UNVERIFIED
    except OSError:
        return _GZIP_UNVERIFIED


@lru_cache(maxsize=256)
def _gzip_copy_problem(path: Path, stamp: tuple[int, ...]) -> VariantProblem | None:
    if stamp[2] > COPY_BYTES:
        return GZIP_CHECK_DEFERRED
    remaining = COPY_BYTES
    try:
        with path.open("rb") as source, _gzip_reader(source, COPY_BYTES) as stream:
            # Reading through EOF checks CRC and ISIZE for every gzip member.
            while block := stream.read(min(1 << 20, remaining + 1)):
                remaining -= len(block)
                if remaining < 0:
                    return GZIP_CHECK_DEFERRED
    except (EOFError, gzip.BadGzipFile, zlib.error):
        return VariantProblem(
            "variant_truncated",
            "This compressed file is cut off or damaged. Get a fresh copy from where it came from.",
        )
    return None


@lru_cache(maxsize=256)
def copy_order_problem(path: Path, _stamp: tuple[int, ...]) -> str | None:
    """Check small inputs early; indexing checks the complete staged copy."""
    if _stamp[2] > COPY_BYTES:
        return None
    seen: set[bytes] = set()
    current: bytes | None = None
    previous = 0
    remaining = COPY_BYTES
    try:
        with path.open("rb") as stream:
            while line := stream.readline(remaining + 1):
                remaining -= len(line)
                if remaining < 0:
                    return None
                if line.startswith(b"#") or not line.strip():
                    continue
                contig, _, rest = line.partition(b"\t")
                position, separator, _ = rest.partition(b"\t")
                if (
                    not contig
                    or not separator
                    or not position.isdigit()
                    or len(position) > 20
                ):
                    return "This VCF contains a record with an invalid position. Review it before making an indexed copy."
                pos = int(position)
                if contig != current:
                    if contig in seen:
                        return UNSORTED_VCF
                    seen.add(contig)
                    current, previous = contig, pos
                elif pos < previous:
                    return UNSORTED_VCF
                else:
                    previous = pos
    except OSError:
        return "The VCF could not be read to check its sort order."
    return None


def new_copy_disk_components(path: Path) -> dict[str, int] | None:
    with path.open("rb") as stream:
        if stream.read(2) == b"\x1f\x8b":
            return None  # gzip ISIZE wraps at 4 GiB and covers only the final member.
    size = path.stat().st_size
    # Allow for incompressible blocks and a separate index in the staging directory.
    return {
        "output": size + (size >> 6) + (64 << 10),
        "indexes": (size >> 2) + (1 << 20),
    }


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

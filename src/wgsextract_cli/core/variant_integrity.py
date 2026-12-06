"""Bounded local diagnosis of variant files without a BGZF terminator."""

import gzip
import re
import zlib
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

from .alignment.splice import BGZF_EOF
from .bgzf import is_bgzf
from .paths import file_generation, is_cloud_offline_path
from .utils import WGSExtractError

_SCAN_BYTES = 1 << 30
_LINE_BYTES = 4 << 20
_CONTIG = re.compile(rb"##contig=<(?:[^>\n]*?,)?ID=([^,>\s]+)")
_LENGTH = re.compile(rb"(?:<|,)length=(\d{1,16})[,>]", re.IGNORECASE)
_PRIMARY = re.compile(rb"(?:chr)?(?:[1-9]|1[0-9]|2[0-2]|[XY])", re.IGNORECASE)
_END = re.compile(rb"(?:^|;)END=(\d{1,16})(?:;|$)")
_RECOVERY = " Get a fresh copy from where it came from."
_MISSING = "The BGZF end marker is missing."


class VariantProblem(NamedTuple):
    code: str
    message: str


def variant_end_stamp(
    path: Path, *, known_bgzf: bool = False
) -> tuple[int, ...] | None:
    if is_cloud_offline_path(path):
        return None
    try:
        stamp = file_generation(path)
        with path.open("rb") as stream:
            if stamp[2] >= len(BGZF_EOF):
                stream.seek(-len(BGZF_EOF), 2)
                if stream.read(len(BGZF_EOF)) == BGZF_EOF:
                    return None
        return stamp if known_bgzf or is_bgzf(str(path)) else None
    except (OSError, WGSExtractError):
        return None


def unverified_variant_end(*, vcf: bool = True) -> VariantProblem:
    return VariantProblem(
        "variant_eof_missing",
        _MISSING
        + (" The file's completeness could not be verified." if vcf else "")
        + _RECOVERY,
    )


def variant_end_problem(path: Path, *, vcf: bool = True) -> VariantProblem | None:
    if (stamp := variant_end_stamp(path)) is None:
        return None
    if not vcf:
        return unverified_variant_end(vcf=False)
    return diagnose_vcf_end(path, stamp)


@lru_cache(maxsize=256)
def diagnose_vcf_end(path: Path, stamp: tuple[int, ...]) -> VariantProblem:
    try:
        detail = _scan_vcf(path) if stamp[2] <= _SCAN_BYTES else None
    except (EOFError, gzip.BadGzipFile, zlib.error):
        return VariantProblem(
            "variant_truncated",
            "This file is damaged or cut off: its compressed data could not be read to the end."
            + _RECOVERY,
        )
    except OSError:
        detail = None
    return detail or unverified_variant_end()


def _scan_vcf(path: Path) -> VariantProblem | None:
    contigs: dict[bytes, int | None] = {}
    seen: set[bytes] = set()
    columns = 0
    last: tuple[bytes, int] | None = None
    last_line = b""
    complete = True
    remaining = _SCAN_BYTES
    with gzip.open(path, "rb") as stream:
        while line := stream.readline(_LINE_BYTES + 1):
            remaining -= len(line)
            if remaining <= 0 or len(line) > _LINE_BYTES:
                return None
            if not columns:
                if _SCAN_BYTES - remaining > _LINE_BYTES:
                    return None
                if match := _CONTIG.match(line):
                    length_match = _LENGTH.search(line)
                    contigs[match[1]] = int(length_match[1]) if length_match else None
                if line.startswith(b"#CHROM\t"):
                    columns = line.count(b"\t") + 1
                continue
            contig, _, rest = line.partition(b"\t")
            position, _, _ = rest.partition(b"\t")
            complete = (
                line.endswith(b"\n")
                and line.count(b"\t") + 1 == columns
                and 0 < len(position) <= 16
                and position.isdigit()
                and int(position) > 0
            )
            if complete:
                last = contig, int(position)
                last_line = line
                if contig in contigs:
                    seen.add(contig)
    if not complete:
        where = f" The last complete record is at {_locus(*last)}." if last else ""
        return VariantProblem(
            "variant_truncated",
            "This file is cut off or malformed: its final record is incomplete."
            + where
            + _RECOVERY,
        )
    if not last or last[0] not in contigs:
        return None
    declared = list(contigs)
    later = declared[declared.index(last[0]) + 1 :]
    missing = [contig for contig in later if contig not in seen]
    length = contigs[last[0]]
    # A masked tail plus empty mitochondrial or small unplaced contigs is normal.
    if (
        length
        and length - _record_end(last_line, last[1]) > max(1_000_000, length // 100)
        and any(
            _PRIMARY.fullmatch(contig) or (contigs[contig] or 0) > 1_000_000
            for contig in missing
        )
    ):
        names = ", ".join(_contig_name(contig) for contig in missing[:24])
        if len(missing) > 24:
            names += f", and {len(missing) - 24} more"
        return VariantProblem(
            "variant_truncated",
            f"This file appears cut off: its last record is at {_locus(*last)}. "
            f"No records were found for later contigs declared in the header: {names}. "
            "Writing or copying may have been interrupted." + _RECOVERY,
        )
    if not later:
        return VariantProblem(
            "variant_eof_missing",
            f"{_MISSING} The final record is complete and reaches the last declared contig "
            f"({_locus(*last)}), but that doesn't prove the file is complete."
            + _RECOVERY,
        )
    return None


def _record_end(line: bytes, pos: int) -> int:
    fields = line.rstrip(b"\r\n").split(b"\t", 8)
    end = _END.search(fields[7]) if len(fields) >= 8 else None
    return (
        max(pos + len(fields[3]) - 1, int(end[1]) if end else pos)
        if len(fields) >= 4
        else pos
    )


def _contig_name(value: bytes) -> str:
    name = value[:80].decode("utf-8", errors="replace")
    return "".join(char if char.isprintable() else "�" for char in name)


def _locus(contig: bytes, pos: int) -> str:
    place = f"{_contig_name(contig)}:{pos:,}"
    return f"{place} ({pos / 1e6:.1f} Mb)" if pos >= 100_000 else place

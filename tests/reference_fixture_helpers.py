"""Synthetic references that match a VCF fixture's REF bases.

Kept apart from ``tests.htslib_helpers`` because building them reads VCF
headers through the CLI's reference and variant-file helpers; tests that only
need htslib skip markers or tiny BAM/FASTA fixtures should not depend on those.
"""

import array
import gzip
import struct
import sys
import zlib
from collections.abc import Iterable
from functools import cache
from pathlib import Path
from typing import BinaryIO

from wgsextract_cli.core.utils import run_command

_BGZF_BLOCK_SIZE = 65_280
_BGZF_EOF = (
    b"\x1f\x8b\x08\x04\x00\x00\x00\x00\x00\xff\x06\x00BC\x02\x00\x1b\x00"
    b"\x03\x00\x00\x00\x00\x00\x00\x00\x00\x00"
)
_BGZF_HEADER_PREFIX = b"\x1f\x8b\x08\x04\x00\x00\x00\x00\x00\xff\x06\x00BC\x02\x00"


def _bgzf_block(data: bytes) -> bytes:
    """Wrap <= 65,280 bytes in a valid BGZF block (RFC 1952 + BC extra field)."""
    compressor = zlib.compressobj(
        zlib.Z_DEFAULT_COMPRESSION, zlib.DEFLATED, -zlib.MAX_WBITS
    )
    compressed = compressor.compress(data) + compressor.flush()
    bsize = 18 + len(compressed) + 8 - 1
    header = _BGZF_HEADER_PREFIX + struct.pack("<H", bsize)
    trailer = struct.pack("<II", zlib.crc32(data) & 0xFFFFFFFF, len(data))
    return header + compressed + trailer


@cache
def _bgzf_a_block() -> bytes:
    return _bgzf_block(b"A" * _BGZF_BLOCK_SIZE)


def _is_gzip_file(path: Path) -> bool:
    with path.open("rb") as raw:
        return raw.read(2) == b"\x1f\x8b"


def _write_synthetic_bgzf_fasta(
    path: Path, contigs: list[tuple[str, int, list[tuple[int, str]]]]
) -> None:
    """Write a BGZF-compressed FASTA plus matching .fai and .gzi indexes directly.

    Repeats a single pre-compressed 65,280-base 'A' block across homopolymer
    stretches so chromosome-scale synthetic references build in milliseconds
    without piping hundreds of megabytes through bgzip and samtools faidx.
    """
    a_block = _bgzf_a_block()
    a_block_len = len(a_block)
    a_batch_count = 256
    a_batch_bytes = a_block * a_batch_count
    comp_off = 0
    uncomp_off = 0
    gzi_words = array.array("Q", [0])
    fai_lines: list[str] = []

    def emit_raw(stream: BinaryIO, data: bytes) -> None:
        nonlocal comp_off, uncomp_off
        if not data:
            return
        for i in range(0, len(data), _BGZF_BLOCK_SIZE):
            piece = data[i : i + _BGZF_BLOCK_SIZE]
            if uncomp_off > 0:
                gzi_words.append(comp_off)
                gzi_words.append(uncomp_off)
            block = _bgzf_block(piece)
            stream.write(block)
            comp_off += len(block)
            uncomp_off += len(piece)

    def emit_homopolymer_a(stream: BinaryIO, count: int) -> None:
        nonlocal comp_off, uncomp_off
        full, rem = divmod(count, _BGZF_BLOCK_SIZE)
        remaining = full
        while remaining:
            batch = min(a_batch_count, remaining)
            start_k = 1 if uncomp_off == 0 else 0
            for k in range(start_k, batch):
                gzi_words.append(comp_off + k * a_block_len)
                gzi_words.append(uncomp_off + k * _BGZF_BLOCK_SIZE)
            stream.write(a_batch_bytes if batch == a_batch_count else a_block * batch)
            comp_off += batch * a_block_len
            uncomp_off += batch * _BGZF_BLOCK_SIZE
            remaining -= batch
        if rem:
            emit_raw(stream, b"A" * rem)

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as stream:
        for chrom, length, positions in contigs:
            emit_raw(stream, f">{chrom}\n".encode())
            seq_start = uncomp_off
            fai_lines.append(
                f"{chrom}\t{length}\t{seq_start}\t{length}\t{length + 1}\n"
            )
            valid = [(p, base) for p, base in positions if 0 <= p < length]
            n_pos = len(valid)
            cursor = 0
            idx = 0
            while cursor < length:
                if idx >= n_pos:
                    emit_homopolymer_a(stream, length - cursor)
                    break
                next_edit = valid[idx][0]
                if next_edit > cursor:
                    emit_homopolymer_a(stream, next_edit - cursor)
                    cursor = next_edit
                limit = min(length, cursor + _BGZF_BLOCK_SIZE)
                group_end = idx
                while group_end + 1 < n_pos and valid[group_end + 1][0] < limit:
                    group_end += 1
                end = valid[group_end][0] + 1
                buf = bytearray(b"A" * (end - cursor))
                while idx <= group_end:
                    pos_i, base = valid[idx]
                    buf[pos_i - cursor] = ord(base)
                    idx += 1
                emit_raw(stream, bytes(buf))
                cursor = end
            emit_raw(stream, b"\n")
        stream.write(_BGZF_EOF)

    Path(f"{path}.fai").write_text("".join(fai_lines), encoding="utf-8")
    gzi_words[0] = (len(gzi_words) - 1) // 2
    gzi_path = Path(f"{path}.gzi")
    if gzi_words.itemsize == 8:
        if sys.byteorder != "little":
            gzi_words.byteswap()
        gzi_path.write_bytes(gzi_words.tobytes())
    else:
        gzi_path.write_bytes(struct.pack(f"<{len(gzi_words)}Q", *gzi_words))


def reference_for_vcf(path: Path, vcf: str | Path, *resources: str | Path) -> Path:
    """A compressed synthetic reference consistent with the fixture's REF bases.

    Builds BGZF blocks and matching .fai/.gzi indexes directly so
    chromosome-scale coordinate fixtures do not require a chromosome-sized
    Python string, an uncompressed disk copy, or cold bgzip/samtools passes.
    """
    from wgsextract_cli.core.ref_library.resolver import header_contig_lengths
    from wgsextract_cli.core.variant_files import match_chromosome_name

    vcf_path = Path(vcf)
    vcf_is_gzip = _is_gzip_file(vcf_path)
    is_bcf = False
    if vcf_is_gzip:
        with gzip.open(vcf_path, "rb") as gz:
            is_bcf = gz.read(4).startswith(b"BCF\x02")

    vcf_records: list[str] = []
    if is_bcf:
        header = run_command(
            ["bcftools", "view", "-h", str(vcf)], capture_output=True
        ).stdout
        vcf_records = run_command(
            ["bcftools", "view", "-H", str(vcf)], capture_output=True
        ).stdout.splitlines()
    else:
        header_lines: list[str] = []
        opener = gzip.open if vcf_is_gzip else open
        with opener(vcf_path, "rt", encoding="utf-8") as source:
            for line in source:
                if line.startswith("#"):
                    header_lines.append(line)
                else:
                    vcf_records.append(line)
        header = "".join(header_lines)

    lengths = header_contig_lengths(header)
    edits: dict[str, dict[int, str]] = {chrom: {} for chrom in lengths}

    def record_edits(lines: Iterable[str]) -> None:
        for line in lines:
            if not line or line.startswith("#"):
                continue
            chrom, pos, _, ref, *_ = line.split("\t")
            chrom = match_chromosome_name(chrom, lengths) or chrom
            for offset, base in enumerate(ref):
                if base != "A":
                    edits[chrom][int(pos) - 1 + offset] = base

    record_edits(vcf_records)
    for file in resources:
        res_path = Path(file)
        opener = gzip.open if _is_gzip_file(res_path) else open
        with opener(res_path, "rt", encoding="utf-8") as source:
            record_edits(source)

    contigs = [
        (chrom, length, sorted(edits[chrom].items()))
        for chrom, length in lengths.items()
    ]
    _write_synthetic_bgzf_fasta(path, contigs)
    return path

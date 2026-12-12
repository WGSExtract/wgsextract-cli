"""Skip markers and tiny indexed files for tests that run samtools/bcftools/htslib."""

import array
import gzip
import hashlib
import random
import struct
import sys
import zlib
from argparse import Namespace
from collections.abc import Iterable, Mapping
from functools import cache
from pathlib import Path
from typing import BinaryIO

import pytest

from tests.prepared_data import cacheable_tool, copy_prepared, prepared_files
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.utils import run_command


def needs_tools(*tools: str) -> pytest.MarkDecorator:
    """Skip unless every tool resolves."""
    missing = [tool for tool in tools if not get_tool_path(tool)]
    return pytest.mark.skipif(bool(missing), reason=f"{'/'.join(missing)} missing")


needs_htslib = needs_tools("bcftools", "bgzip", "tabix", "samtools")


def bgzip_index(plain_vcf: str | Path, out: str | Path | None = None) -> str:
    """bgzip a plain VCF to ``out`` (default ``<plain_vcf>.gz``), remove the
    plain file, as ``bgzip`` does, and tabix the result."""
    out = str(out or f"{plain_vcf}.gz")
    with open(out, "wb") as f:
        run_command([get_tool_path("bgzip"), "-c", str(plain_vcf)], stdout=f)
    Path(plain_vcf).unlink()
    run_command([get_tool_path("tabix"), "-f", "-p", "vcf", out])
    return out


def write_build_vcf(path: Path, build: str = "GRCh38") -> Path:
    length = 248956422 if build == "GRCh38" else 249250621
    path.write_text(
        f"##fileformat=VCFv4.2\n##contig=<ID=1,length={length},assembly={build}>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "1\t2\t.\tA\tG\t.\tPASS\t.\n",
        encoding="utf-8",
    )
    return path


def write_fasta(
    path: Path, seqs: Mapping[str, str], *, assembly: str | None = None
) -> Path:
    """Write and index a FASTA, optionally declaring its assembly in a .dict."""
    content = "".join(f">{name}\n{seq}\n" for name, seq in seqs.items()).encode()
    samtools = get_tool_path("samtools")
    assert samtools is not None

    def write(fasta: Path) -> None:
        fasta.write_bytes(content)
        run_command([samtools, "faidx", str(fasta)])
        if assembly:
            run_command(
                [
                    samtools,
                    "dict",
                    "-a",
                    assembly,
                    "-o",
                    str(fasta.with_suffix(".dict")),
                    str(fasta),
                ]
            )

    if not cacheable_tool(samtools):
        path.parent.mkdir(parents=True, exist_ok=True)
        write(path)
    else:

        def build(root: Path) -> None:
            write(root / "ref.fa")

        names = (
            ("ref.fa", "ref.fa.fai", "ref.dict")
            if assembly
            else ("ref.fa", "ref.fa.fai")
        )
        key = content + b"\0" + assembly.encode() if assembly else content
        root = prepared_files(key, samtools, names, build)
        copy_prepared(root / "ref.fa", path)
        copy_prepared(root / "ref.fa.fai", Path(str(path) + ".fai"))
        if assembly:
            copy_prepared(root / "ref.dict", path.with_suffix(".dict"))
    return path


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


T2T_CONTIGS = {"chr1": 248387328, "chrX": 154259566, "chrY": 62460029, "chrM": 16569}


def t2t_stand_in(directory: Path, *names: str) -> tuple[str, list[str]]:
    """A FASTA indexed with T2T-CHM13v2.0's lengths (its sequence is a
    stand-in) and read-less BAMs whose headers list those contigs, one per
    name: inputs a command recognises as T2T without a real genome."""
    fasta = directory / "chm13_stand_in.fa"
    fasta.write_text("".join(f">{name}\nA\n" for name in T2T_CONTIGS), encoding="utf-8")
    Path(f"{fasta}.fai").write_text(
        "".join(f"{name}\t{length}\t0\t1\t2\n" for name, length in T2T_CONTIGS.items()),
        encoding="utf-8",
    )
    header = ["@HD\tVN:1.6\tSO:coordinate"] + [
        f"@SQ\tSN:{name}\tLN:{length}" for name, length in T2T_CONTIGS.items()
    ]
    bams = [sam_to_bam(header, directory / f"{name}.bam") for name in names]
    return str(fasta), bams


def sam_to_bam(lines: Iterable[str], bam_path: Path) -> str:
    """Write SAM lines (header included) beside ``bam_path``, then sort and index."""
    sam = bam_path.with_suffix(".sam")
    sam.write_text("\n".join(lines) + "\n", encoding="utf-8")
    samtools = get_tool_path("samtools")
    assert samtools is not None
    if not cacheable_tool(samtools):
        run_command([samtools, "sort", "-o", str(bam_path), str(sam)])
        run_command([samtools, "index", str(bam_path)])
        return str(bam_path)
    content = sam.read_bytes()

    def build(root: Path) -> None:
        cached_sam = root / "s.sam"
        cached_sam.write_bytes(content)
        run_command([samtools, "sort", "-o", str(root / "s.bam"), str(cached_sam)])
        run_command([samtools, "index", str(root / "s.bam")])

    root = prepared_files(content, samtools, ("s.bam", "s.bam.bai"), build)
    copy_prepared(root / "s.bam", bam_path)
    copy_prepared(root / "s.bam.bai", Path(str(bam_path) + ".bai"))
    return str(bam_path)


def snp_sample(
    work: Path,
    read_group: str = "@RG\tID:rg\tSM:S",
    snps: Iterable[int] = (1000, 1550),
    tags: str = "",
    contig: str = "chr1",
    *,
    assembly: str | None = None,
) -> Namespace:
    """A 3 kb ``contig`` (chr1) and a sample homozygous for SNPs at 1-based ``snps``, as a
    BAM and a CRAM with 20x single-end coverage over 500-2500 in the read group
    ``read_group`` (ID rg), each read with the extra SAM ``tags``. ``calls``
    are their (CHROM, POS, REF, ALT, GT)."""
    rng = random.Random(7)
    ref = "".join(rng.choice("ACGT") for _ in range(3000))
    sample, calls = list(ref), []
    for pos in snps:
        sample[pos - 1] = {"A": "C", "C": "G", "G": "T", "T": "A"}[ref[pos - 1]]
        calls.append((contig, str(pos), ref[pos - 1], sample[pos - 1], "1/1"))
    fasta = write_fasta(work / "ref.fa", {contig: ref}, assembly=assembly)
    lines = ["@HD\tVN:1.6\tSO:unsorted", f"@SQ\tSN:{contig}\tLN:3000", read_group]
    for i, start in enumerate(range(500, 2400, 5)):
        lines.append(
            f"r{i}\t{16 if i % 2 else 0}\t{contig}\t{start}\t60\t100M\t*\t0\t0\t"
            f"{''.join(sample[start - 1 : start + 99])}\t{'I' * 100}\tRG:Z:rg{tags}"
        )
    bam = sam_to_bam(lines, work / "s.bam")
    cram = str(work / "s.cram")
    samtools = get_tool_path("samtools")
    assert samtools is not None
    if not cacheable_tool(samtools):
        run_command([samtools, "view", "-C", "-T", str(fasta), "-o", cram, bam])
        run_command([samtools, "index", cram])
    else:
        fasta_path = fasta.resolve()
        fasta_digest = hashlib.sha256(fasta.read_bytes()).digest()
        key = (
            Path(bam).read_bytes()
            + b"\0"
            + str(fasta_path).encode()
            + b"\0"
            + fasta_digest
        )

        def build_cram(root: Path) -> None:
            run_command(
                [
                    samtools,
                    "view",
                    "-C",
                    "-T",
                    str(fasta),
                    "-o",
                    str(root / "s.cram"),
                    bam,
                ]
            )
            run_command([samtools, "index", str(root / "s.cram")])

        prepared = prepared_files(key, samtools, ("s.cram", "s.cram.crai"), build_cram)
        copy_prepared(prepared / "s.cram", Path(cram))
        copy_prepared(prepared / "s.cram.crai", Path(cram + ".crai"))
    return Namespace(ref=str(fasta), bam=bam, cram=cram, calls=calls)


def soft_mask_reference(reference: str, path: Path, start: int, end: int) -> str:
    """Copy a tiny fixture FASTA, masking the 1-based inclusive interval."""
    sequences = {}
    for entry in Path(reference).read_text(encoding="utf-8").split(">")[1:]:
        name, *lines = entry.splitlines()
        seq = "".join(lines)
        sequences[name] = seq[: start - 1] + seq[start - 1 : end].lower() + seq[end:]
    return str(write_fasta(path, sequences))


def vcf_body(path: str | Path) -> bytes:
    with gzip.open(path, "rb") as stream:
        return b"".join(line for line in stream if not line.startswith(b"#"))


def caller_output_names(directory: Path) -> list[str]:
    """Include leftover scratch files, but exclude persistent publisher locks."""
    return sorted(
        p.name for p in directory.iterdir() if not p.match(".wgse_publish-*.guard")
    )


def vcf_calls(vcf: str | Path, region: str | None = None) -> list[tuple[str, ...]]:
    """(CHROM, POS, REF, ALT, GT) of each record of a single-sample VCF, or of
    those in ``region``, read through its index."""
    fmt = "%CHROM %POS %REF %ALT [%GT]\n"
    where = ["-r", region] if region else []
    query = [get_tool_path("bcftools"), "query", "-f", fmt, *where, str(vcf)]
    out = run_command(query, capture_output=True).stdout
    return [tuple(line.split()) for line in out.splitlines()]


def run_wgsextract(*argv: str) -> None:
    """Parse a command line as `wgsextract` does and run the command, letting
    its WGSExtractError propagate instead of exiting."""
    from wgsextract_cli.cli.parser import build_parser, parse_args

    args, _ = parse_args(*build_parser(lazy=True), list(argv))
    args.func(args)


def write_read_pairs(
    genome: str, r1: Path, r2: Path, starts: Iterable[int], frag: int = 300
) -> None:
    """Write 100 bp FR read pairs from ``frag``-bp fragments of ``genome`` at
    ``starts``, named p0, p1, ..."""
    comp = str.maketrans("ACGT", "TGCA")
    with open(r1, "w", encoding="utf-8") as f1, open(r2, "w", encoding="utf-8") as f2:
        for i, start in enumerate(starts):
            piece = genome[start : start + frag]
            f1.write(f"@p{i}\n{piece[:100]}\n+\n{'I' * 100}\n")
            f2.write(f"@p{i}\n{piece[-100:].translate(comp)[::-1]}\n+\n{'I' * 100}\n")


def require_runnable(*tools: str) -> None:
    """Skip the running test unless the CLI's own dependency check passes, in
    the test's environment. Where a runtime finds a tool by name but can't run
    it (freebayes and GATK on the Windows runners' WSL), needs_tools passes and
    the command would refuse."""
    from wgsextract_cli.core.dependency_checks import verify_dependencies
    from wgsextract_cli.core.utils import WGSExtractError

    try:
        verify_dependencies(list(tools))
    except (WGSExtractError, SystemExit):
        pytest.skip(f"{'/'.join(tools)} not runnable here")

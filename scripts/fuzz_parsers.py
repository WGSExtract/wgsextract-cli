#!/usr/bin/env python3
"""Local on-demand fuzz harness for WGS Extract custom parsers.

Strictly for local/on-demand developer runs — never collected by pytest or
wired into PR CI workflows.

Usage:
  python scripts/fuzz_parsers.py --iterations 1000 --seed 1
  python scripts/fuzz_parsers.py --target dfasta --iterations 2000 --seed 42
"""

from __future__ import annotations

import argparse
import gzip
import http.client
import io
import random
import signal
import struct
import sys
import tempfile
import time
import traceback
import tracemalloc
import zipfile
import zlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import FrameType

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
for _entry in (str(ROOT), str(SRC)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from scripts.ci_certify_inputs import expected_bgzf_fasta_indexes  # noqa: E402
from wgsextract_cli.core.alignment.cram_header import (  # noqa: E402
    read_cram_header_stream,
)
from wgsextract_cli.core.artifact_facts import read_header_stream  # noqa: E402
from wgsextract_cli.core.bgzf import is_bgzf_stream  # noqa: E402
from wgsextract_cli.core.genome_library import (  # noqa: E402
    genome_folder,
    read_genome_config,
)
from wgsextract_cli.core.microarray.raw_parse import parse_raw_file  # noqa: E402
from wgsextract_cli.core.microarray.revisions import (  # noqa: E402
    decode_sketch,
    encode_sketch,
    raw_header_identity,
    read_raw_export,
)
from wgsextract_cli.core.mygenomes.catalog import (  # noqa: E402
    entry_from_raw,
    folder_name,
    is_malformed_catalog,
)
from wgsextract_cli.core.mygenomes.facts import mtdna_fasta_build_stream  # noqa: E402
from wgsextract_cli.core.mygenomes.not_genomes import header_only  # noqa: E402
from wgsextract_cli.core.raw._io import (  # noqa: E402
    build_insertion_contig,
    iter_main_sequences,
    parse_region_spec,
    peek_dfna_header_stream,
    scan_insertions_and_metadata,
)
from wgsextract_cli.core.raw.diploid_codes import (  # noqa: E402
    align_allele_to_ref,
    decode_diploid_base,
    decode_insertion_seq,
    parse_fasta_header,
    parse_insertion_anchor,
)
from wgsextract_cli.core.raw.reader import (  # noqa: E402
    _GziIndex,
    is_dfasta_header,
    parse_fai,
)
from wgsextract_cli.core.utils import WGSExtractError  # noqa: E402
from wgsextract_cli.server.http_request import (  # noqa: E402
    body_length,
    check_http_singletons,
    decode_body,
    require_empty_body,
    require_json,
)
from wgsextract_cli.server.library_registry import LibraryRegistry  # noqa: E402
from wgsextract_cli.server.listener import (  # noqa: E402
    check_headers,
    exact_headers,
    local_hosts,
    parse_listener,
)
from wgsextract_cli.server.operations import RequestError  # noqa: E402

TARGETS: tuple[str, ...] = ("dfasta", "microarray", "bgzf", "http", "mygenomes")

_INTERESTING_BYTES: tuple[bytes, ...] = (
    b"\x00",
    b"\xff",
    b"\x7f",
    b"\x80",
    b"\r\n",
    b"\n",
    b"\t",
    b">",
    b"[",
    b"]",
    b"=",
    b'"',
    b",",
    b":",
    b"{",
    b"}",
    b"\x1f\x8b\x08\x04",
    b"PK\x03\x04",
    b"CRAM\x03\x00",
    b"BAM\x01",
    b"BCF\x02\x02",
)


class CaseTimeoutError(Exception):
    """Raised when a single fuzz input exceeds the per-case timeout."""


class MemoryGrowthError(Exception):
    """Raised when a single fuzz input exceeds the peak memory allocation budget."""


@dataclass(frozen=True)
class Failure:
    target: str
    iteration: int
    seed: int
    kind: str
    message: str
    payload_hex: str
    trace: str


@dataclass
class TargetSummary:
    target: str
    iterations: int = 0
    expected_errors: int = 0
    ok_parses: int = 0
    elapsed_seconds: float = 0.0
    peak_alloc_bytes: int = 0
    failures: list[Failure] = field(default_factory=list)


def _bgzf_block(data: bytes) -> bytes:
    """Build a valid BGZF block holding ``data``."""
    compressor = zlib.compressobj(
        level=zlib.Z_DEFAULT_COMPRESSION,
        method=zlib.DEFLATED,
        wbits=-zlib.MAX_WBITS,
    )
    deflated = compressor.compress(data) + compressor.flush()
    bsize = 18 + len(deflated) + 8 - 1
    header = (
        b"\x1f\x8b\x08\x04"
        + b"\x00\x00\x00\x00\x00\xff"
        + struct.pack("<H", 6)
        + b"BC"
        + struct.pack("<HH", 2, bsize)
    )
    trailer = struct.pack("<II", zlib.crc32(data) & 0xFFFFFFFF, len(data) & 0xFFFFFFFF)
    return header + deflated + trailer


def _make_single_zip(member_name: str, content: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(member_name, content)
    return buf.getvalue()


def _make_minimal_cram_header(sam_text: bytes) -> bytes:
    """Build a minimal valid CRAM 3.0 header container carrying ``sam_text``."""
    definition = b"CRAM\x03\x00" + b"fuzz".ljust(20, b"\x00")
    block_payload = struct.pack("<i", len(sam_text)) + sam_text
    block_head = (
        bytes([0, 0, 0])
        + _encode_itf8(len(block_payload))
        + _encode_itf8(len(block_payload))
    )
    block_crc = struct.pack("<I", zlib.crc32(block_head + block_payload) & 0xFFFFFFFF)
    block = block_head + block_payload + block_crc
    container_meta = (
        struct.pack("<i", len(block))
        + b"\x00\x00\x00"  # ref id, start, span
        + b"\x00"  # alignment records = 0
        + b"\x00\x00"  # record counter, base count
        + b"\x01\x00"  # 1 block, 0 landmarks
    )
    container_crc = struct.pack("<I", zlib.crc32(container_meta) & 0xFFFFFFFF)
    return definition + container_meta + container_crc + block


def _encode_itf8(value: int) -> bytes:
    if value < 0x80:
        return bytes([value])
    if value < 0x4000:
        return bytes([0x80 | (value >> 8), value & 0xFF])
    return struct.pack(">I", 0xE0000000 | value)


def _seed_corpus() -> dict[str, list[bytes]]:
    dfna_plain = (
        b">chr1 [LN=10] [M5=0123456789abcdef0123456789abcdef] "
        b"[format=wgse-diploid-fasta/1] [assembly_type=diploid]\n"
        b"ACGTaRY-NB\n"
        b">chr1_5 [LN=2] [anchor=chr1:5] [alleles=AT,G]\n"
        b"WB\n"
    )
    fai_valid = b"chr1\t10\t95\t10\t11\nchr1_5\t2\t155\t2\t3\n"
    gzi_valid = struct.pack("<QQQ", 1, 28, 100)

    raw_23andme = (
        b"# This data file generated by 23andMe at: Mon Jan 01 00:00:00 2024\n"
        b"# build 37\n"
        b"# rsid\tchromosome\tposition\tgenotype\n"
        b"rs1\t1\t100\tAA\n"
        b"rs2\tX\t200\tG\n"
        b"rs3\tMT\t300\t--\n"
    )
    raw_ancestry = (
        b"#AncestryDNA raw data download\n"
        b"# build 37\n"
        b"rsid\tchromosome\tposition\tallele1\tallele2\n"
        b"rs1\t1\t100\tA\tG\n"
        b"rs2\t23\t200\tC\tC\n"
    )
    raw_ftdna = (
        b"RSID,CHROMOSOME,POSITION,RESULT\n"
        b'"rs1","1","100","CT"\n'
        b'"rs2","23","200","--"\n'
    )
    sketch_sample = encode_sketch((1, 42, 999)).encode("ascii")

    bgzf_one = _bgzf_block(b">chr1\nACGTACGT\nACGT\n") + _bgzf_block(b"")
    bgzf_two = (
        _bgzf_block(b">chr1\nACGT")
        + _bgzf_block(b"ACGT\n>chr2\nTTTT\n")
        + _bgzf_block(b"")
    )
    bgzf_crlf = _bgzf_block(b">chr1\r\nACGT\r\nAC\r\n") + _bgzf_block(b"")
    bam_sam = b"@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:100\n"
    bam_bytes = gzip.compress(
        b"BAM\x01" + struct.pack("<i", len(bam_sam)) + bam_sam + struct.pack("<i", 0)
    )
    bcf_text = b"##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
    bcf_bytes = b"BCF\x02\x02" + struct.pack("<i", len(bcf_text)) + bcf_text
    cram_bytes = _make_minimal_cram_header(bam_sam)

    http_valid = (
        b"Host: 127.0.0.1:8080\r\n"
        b"Content-Type: application/json; charset=utf-8\r\n"
        b"Content-Length: 14\r\n"
        b"Authorization: Bearer secret\r\n"
        b"\r\n"
        b'{"key": "val"}'
    )
    http_dup = (
        b"Host: 127.0.0.1:8080\r\nHost: 127.0.0.1:8080\r\nContent-Length: 2\r\n\r\n{}"
    )
    http_chunked = (
        b"Host: localhost:8080\r\n"
        b"Transfer-Encoding: chunked\r\n"
        b"Content-Type: application/json\r\n"
        b"\r\n"
        b"0\r\n\r\n"
    )
    http_nested = (
        b"Content-Type: application/json\r\n"
        b"Content-Length: 400\r\n"
        b"\r\n" + b"[" * 200 + b"]" * 200
    )

    toml_valid = (
        b'alignment = "sample.cram"\n'
        b'vcf = "sample.vcf.gz"\n\n'
        b"[entry]\n"
        b'name = "Sample One"\n'
        b'kind = "genome"\n'
        b'excluded = ["old.bam"]\n\n'
        b"[[files]]\n"
        b'path = "sample.cram"\n'
        b'role = "alignment"\n'
        b'origin = "lab"\n'
        b"size = 1024\n"
    )
    toml_malformed = b'entry = "not-a-table"\n[[files]]\npath = 123\nrole = "unknown"\n'
    json_registry = (
        b'{"revision":"abc","assignments":{"f1":"p1"},'
        b'"people":{"p1":{"name":"Sample"}},"visibility":{},'
        b'"origins":{"f1":"lab"}}'
    )
    mtdna_fasta = b">chrM\n" + (b"ACGT" * 20) + b"\n"

    return {
        "dfasta": [
            dfna_plain,
            gzip.compress(dfna_plain),
            fai_valid,
            gzi_valid,
            b">HLA-A*01:01:01:01:1-10 [LN=10]\nACGTACGTAC\n",
        ],
        "microarray": [
            raw_23andme,
            raw_ancestry,
            raw_ftdna,
            gzip.compress(raw_23andme),
            _make_single_zip("raw.txt", raw_23andme),
            sketch_sample,
        ],
        "bgzf": [
            bgzf_one,
            bgzf_two,
            bgzf_crlf,
            bam_bytes,
            bcf_bytes,
            cram_bytes,
            bcf_text,
        ],
        "http": [
            http_valid,
            http_dup,
            http_chunked,
            http_nested,
            b"127.0.0.1:8080\r\n\r\n",
            b"[::1]:8080\r\n\r\n",
        ],
        "mygenomes": [
            toml_valid,
            toml_malformed,
            json_registry,
            b'{"a": "b"}',
            mtdna_fasta,
            raw_23andme[:120],
        ],
    }


def mutate_payload(rng: random.Random, corpus: list[bytes], max_bytes: int) -> bytes:
    """Generate one bounded mutated byte payload using deterministic RNG."""
    op = rng.randrange(6)
    if op == 0 or not corpus:
        length = rng.randint(0, min(max_bytes, 512))
        return rng.randbytes(length)

    base = bytearray(rng.choice(corpus))
    if op == 1:
        # Bit flips
        if base:
            for _ in range(rng.randint(1, 16)):
                pos = rng.randrange(len(base))
                base[pos] ^= 1 << rng.randrange(8)
    elif op == 2:
        # Truncation or random slice
        if base:
            cut = rng.randint(0, len(base))
            base = base[:cut] if rng.random() < 0.7 else base[cut:]
    elif op == 3:
        # Splice two seeds (or insert random bytes)
        other = rng.choice(corpus)
        split_a = rng.randint(0, len(base))
        split_b = rng.randint(0, len(other))
        mid = rng.randbytes(rng.randint(0, 32)) if rng.random() < 0.5 else b""
        base = bytearray(base[:split_a] + mid + other[split_b:])
    elif op == 4:
        # Inject interesting tokens/delimiters
        for _ in range(rng.randint(1, 6)):
            token = rng.choice(_INTERESTING_BYTES)
            pos = rng.randint(0, len(base))
            base[pos:pos] = token
    else:
        # Repeat a slice to stress line/header/nesting parsers (bounded)
        if base:
            start = rng.randrange(len(base))
            end = min(len(base), start + rng.randint(1, 32))
            chunk = bytes(base[start:end])
            repeat = rng.randint(2, 64)
            pos = rng.randint(0, len(base))
            base[pos:pos] = chunk * repeat

    if len(base) > max_bytes:
        del base[max_bytes:]
    return bytes(base)


@contextmanager
def _case_timeout(seconds: float) -> Iterator[None]:
    """Enforce a per-case timeout (SIGALRM on POSIX, wall-clock fallback elsewhere)."""
    if seconds <= 0:
        yield
        return

    start = time.monotonic()
    sigalrm = getattr(signal, "SIGALRM", None)
    setitimer = getattr(signal, "setitimer", None)
    itimer_real = getattr(signal, "ITIMER_REAL", None)

    if sigalrm is not None and setitimer is not None and itimer_real is not None:

        def _handle_alarm(_signum: int, _frame: FrameType | None) -> None:
            raise CaseTimeoutError(f"Exceeded per-case timeout of {seconds:.2f}s")

        previous = signal.signal(sigalrm, _handle_alarm)
        setitimer(itimer_real, seconds)
        try:
            yield
        finally:
            setitimer(itimer_real, 0.0)
            signal.signal(sigalrm, previous)
    else:
        yield
        elapsed = time.monotonic() - start
        if elapsed > seconds:
            raise CaseTimeoutError(
                f"Exceeded per-case timeout of {seconds:.2f}s (took {elapsed:.2f}s)"
            )


def _fuzz_dfasta(payload: bytes, workdir: Path) -> bool:
    """Exercise dFASTA header, code, region, FAI, GZI, and streaming parsers.

    Returns True if all sub-calls succeeded without expected parse errors.
    """
    expected_hit = False
    text = payload.decode("utf-8", errors="replace")
    lines = text.splitlines()
    first_line = lines[0] if lines else ""
    known = {"chr1", "chr2", "chrX", "HLA-A*01:01:01:01"}

    header = parse_fasta_header(first_line)
    is_dfasta_header(first_line)
    try:
        parse_insertion_anchor(header, known)
    except WGSExtractError:
        expected_hit = True

    for ch in text[:12]:
        try:
            decode_diploid_base(ch)
        except WGSExtractError:
            expected_hit = True

    try:
        decode_insertion_seq(text[:64])
    except WGSExtractError:
        expected_hit = True

    ref_tok = text[:16]
    alt_tok = text[16:48]
    if ref_tok:
        align_allele_to_ref(ref_tok, alt_tok)

    for strict in (True, False):
        try:
            parse_region_spec(first_line[:64], known_contigs=known, strict=strict)
        except WGSExtractError:
            expected_hit = True

    seq_tok = lines[1][:64] if len(lines) > 1 else text[:32]
    try:
        build_insertion_contig(header, seq_tok)
    except WGSExtractError:
        expected_hit = True

    peek_dfna_header_stream(io.BytesIO(payload), max_bytes=4096)

    fai_path = workdir / "sample.dfna.fai"
    fai_path.write_bytes(payload)
    try:
        parse_fai(fai_path)
    except WGSExtractError:
        expected_hit = True

    gzi_path = workdir / "sample.dfna.gzi"
    gzi_path.write_bytes(payload)
    try:
        _GziIndex.load(gzi_path)
    except WGSExtractError:
        expected_hit = True

    dfna_path = workdir / "sample.dfna"
    dfna_path.write_bytes(payload)
    try:
        scan_insertions_and_metadata(str(dfna_path), known)
        list(iter_main_sequences(str(dfna_path), known))
    except (WGSExtractError, OSError, EOFError, gzip.BadGzipFile, zlib.error):
        expected_hit = True

    return not expected_hit


def _fuzz_microarray(payload: bytes, workdir: Path) -> bool:
    """Exercise microarray raw export/file parsing, header identity, and sketch decoding."""
    expected_hit = False
    raw_path = workdir / "sample_raw.txt"
    raw_path.write_bytes(payload)

    try:
        read_raw_export(raw_path)
    except WGSExtractError:
        expected_hit = True

    try:
        parse_raw_file(raw_path, template_roots=())
    except WGSExtractError:
        expected_hit = True

    text = payload.decode("utf-8", errors="replace")
    raw_header_identity(text[:512])
    token = text.strip().split(None, 1)[0] if text.strip() else ""
    try:
        decode_sketch(token)
    except ValueError:
        expected_hit = True

    return not expected_hit


def _fuzz_bgzf(payload: bytes, workdir: Path) -> bool:
    """Exercise BGZF/FASTA index verification, BGZF detection, CRAM and artifact headers."""
    expected_hit = False
    bgzf_path = workdir / "sample.fa.gz"
    bgzf_path.write_bytes(payload)

    try:
        expected_bgzf_fasta_indexes(bgzf_path)
    except ValueError:
        expected_hit = True

    is_bgzf_stream(io.BytesIO(payload))
    read_cram_header_stream(io.BytesIO(payload), limit=65536)
    for kind in ("bam", "bcf", "vcf", "cram"):
        read_header_stream(io.BytesIO(payload), kind, limit=65536)

    return not expected_hit


def _fuzz_http(payload: bytes, _workdir: Path) -> bool:
    """Exercise HTTP framing, header singleton/auth/origin checks, and JSON body decoding."""
    expected_hit = False
    if b"\r\n\r\n" in payload:
        raw_headers, raw_body = payload.split(b"\r\n\r\n", 1)
    elif b"\n\n" in payload:
        raw_headers, raw_body = payload.split(b"\n\n", 1)
    else:
        raw_headers, raw_body = payload, b""

    try:
        headers = http.client.parse_headers(io.BytesIO(raw_headers + b"\r\n\r\n"))
    except http.client.HTTPException:
        return False

    checks: tuple[Callable[[], object], ...] = (
        lambda: check_http_singletons(headers),
        lambda: body_length(headers, required=True, max_bytes=1 << 20),
        lambda: body_length(headers, required=False, max_bytes=1 << 20),
        lambda: require_json(headers),
        lambda: require_empty_body(headers),
        lambda: decode_body(raw_body, headers),
        lambda: check_headers(headers.get, local_hosts(8080), "secret", "server.json"),
    )
    for fn in checks:
        try:
            fn()
        except RequestError:
            expected_hit = True

    first_line = payload.decode("utf-8", errors="replace").splitlines()
    candidate = first_line[0][:64] if first_line else ""
    try:
        parse_listener(candidate, 8080)
    except ValueError:
        expected_hit = True
    try:
        exact_headers(candidate, origins=False)
    except ValueError:
        expected_hit = True
    try:
        exact_headers(candidate, origins=True)
    except ValueError:
        expected_hit = True

    return not expected_hit


def _fuzz_mygenomes(payload: bytes, workdir: Path) -> bool:
    """Exercise mygenomes TOML catalog, library JSON preview, mtDNA FASTA, and helpers."""
    expected_hit = False

    toml_path = workdir / "genome-config.toml"
    toml_path.write_bytes(payload)
    try:
        raw = read_genome_config(toml_path)
    except WGSExtractError:
        expected_hit = True
    else:
        is_malformed_catalog(raw, workdir)
        entry_from_raw(workdir, "sample", raw)

    json_path = workdir / "library.json"
    json_path.write_bytes(payload)
    LibraryRegistry(json_path).preview_registry()

    text = payload.decode("utf-8", errors="replace")
    first_line = text.splitlines()[0][:64] if text.splitlines() else ""
    try:
        genome_folder(workdir, first_line)
    except WGSExtractError:
        expected_hit = True

    folder_name(first_line)
    header_only(payload)
    mtdna_fasta_build_stream(io.BytesIO(payload))

    return not expected_hit


_RUNNERS: dict[str, Callable[[bytes, Path], bool]] = {
    "dfasta": _fuzz_dfasta,
    "microarray": _fuzz_microarray,
    "bgzf": _fuzz_bgzf,
    "http": _fuzz_http,
    "mygenomes": _fuzz_mygenomes,
}


def run_target(
    target: str,
    *,
    iterations: int,
    seed: int,
    max_bytes: int,
    timeout: float,
    max_mem_bytes: int,
    max_failures: int,
    repro_payload: bytes | None = None,
) -> TargetSummary:
    summary = TargetSummary(target=target)
    runner = _RUNNERS[target]
    corpus = _seed_corpus()[target]
    rng = random.Random(seed ^ (TARGETS.index(target) * 0x9E3779B1))

    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix=f"wgse-fuzz-{target}-") as tmp:
        workdir = Path(tmp)
        total = 1 if repro_payload is not None else iterations
        for idx in range(total):
            payload = (
                repro_payload
                if repro_payload is not None
                else mutate_payload(rng, corpus, max_bytes)
            )
            summary.iterations += 1
            tracemalloc.start()
            try:
                with _case_timeout(timeout):
                    ok = runner(payload, workdir)
                _cur, peak = tracemalloc.get_traced_memory()
                if peak > summary.peak_alloc_bytes:
                    summary.peak_alloc_bytes = peak
                if max_mem_bytes > 0 and peak > max_mem_bytes:
                    raise MemoryGrowthError(
                        f"Peak allocation {peak / (1 << 20):.2f} MiB exceeded "
                        f"limit {max_mem_bytes / (1 << 20):.2f} MiB"
                    )
                if ok:
                    summary.ok_parses += 1
                else:
                    summary.expected_errors += 1
            except CaseTimeoutError as exc:
                summary.failures.append(
                    Failure(
                        target=target,
                        iteration=idx,
                        seed=seed,
                        kind="timeout",
                        message=str(exc),
                        payload_hex=payload.hex(),
                        trace="",
                    )
                )
            except MemoryGrowthError as exc:
                summary.failures.append(
                    Failure(
                        target=target,
                        iteration=idx,
                        seed=seed,
                        kind="memory",
                        message=str(exc),
                        payload_hex=payload.hex(),
                        trace="",
                    )
                )
            except Exception as exc:  # noqa: BLE001
                summary.failures.append(
                    Failure(
                        target=target,
                        iteration=idx,
                        seed=seed,
                        kind=type(exc).__name__,
                        message=str(exc),
                        payload_hex=payload.hex(),
                        trace=traceback.format_exc(),
                    )
                )
            finally:
                tracemalloc.stop()

            if len(summary.failures) >= max_failures:
                break

    summary.elapsed_seconds = time.perf_counter() - started
    return summary


def _print_report(summaries: list[TargetSummary], *, seed: int) -> None:
    print(f"Fuzz summary (seed={seed}):")
    print(
        f"{'target':<12} {'iters':>7} {'ok':>7} {'expected_err':>12} "
        f"{'failures':>8} {'peak_mib':>9} {'time_s':>8}"
    )
    print("-" * 69)
    for item in summaries:
        print(
            f"{item.target:<12} {item.iterations:>7} {item.ok_parses:>7} "
            f"{item.expected_errors:>12} {len(item.failures):>8} "
            f"{item.peak_alloc_bytes / (1 << 20):>9.2f} {item.elapsed_seconds:>8.2f}"
        )

    failures = [fail for item in summaries for fail in item.failures]
    if not failures:
        print("\nResult: PASS (0 unexpected crashes, timeouts, or memory spikes)")
        return

    print(f"\nResult: FAIL ({len(failures)} unexpected failure(s))")
    for fail in failures:
        preview = (
            fail.payload_hex
            if len(fail.payload_hex) <= 256
            else fail.payload_hex[:256] + f"... ({len(fail.payload_hex) // 2} bytes)"
        )
        print(
            f"\n[{fail.target}] iter={fail.iteration} seed={fail.seed} "
            f"kind={fail.kind}: {fail.message}"
        )
        print(
            f"  repro: python scripts/fuzz_parsers.py --target {fail.target} "
            f"--seed {fail.seed} --repro-hex {fail.payload_hex}"
        )
        print(f"  input_hex: {preview}")
        if fail.trace:
            for line in fail.trace.rstrip().splitlines()[-6:]:
                print(f"    {line}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Local on-demand fuzz harness for WGS Extract custom parsers "
            "(not collected by pytest or PR CI)."
        )
    )
    parser.add_argument(
        "--target",
        choices=("all", *TARGETS),
        default="all",
        help="Parser group to fuzz (default: all).",
    )
    parser.add_argument(
        "--iterations",
        type=int,
        default=1000,
        help="Mutations per target (default: 1000).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=1,
        help="Deterministic PRNG seed (default: 1).",
    )
    parser.add_argument(
        "--max-bytes",
        type=int,
        default=4096,
        help="Maximum payload size in bytes (default: 4096).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=2.0,
        help="Per-case timeout in seconds (default: 2.0).",
    )
    parser.add_argument(
        "--max-mem-mb",
        type=float,
        default=64.0,
        help="Per-case peak traced allocation limit in MiB (default: 64.0).",
    )
    parser.add_argument(
        "--max-failures",
        type=int,
        default=5,
        help="Stop a target after recording this many failures (default: 5).",
    )
    parser.add_argument(
        "--repro-hex",
        type=str,
        default=None,
        help="Replay a single hex-encoded payload against --target (must be a specific target).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.iterations < 1:
        print("--iterations must be >= 1", file=sys.stderr)
        return 2
    if args.max_bytes < 1:
        print("--max-bytes must be >= 1", file=sys.stderr)
        return 2

    repro_payload: bytes | None = None
    if args.repro_hex is not None:
        if args.target == "all":
            print("--repro-hex requires a specific --target", file=sys.stderr)
            return 2
        try:
            repro_payload = bytes.fromhex(args.repro_hex)
        except ValueError as exc:
            print(f"Invalid --repro-hex value: {exc}", file=sys.stderr)
            return 2

    selected = TARGETS if args.target == "all" else (args.target,)
    max_mem_bytes = int(args.max_mem_mb * (1 << 20)) if args.max_mem_mb > 0 else 0

    summaries = [
        run_target(
            target,
            iterations=args.iterations,
            seed=args.seed,
            max_bytes=args.max_bytes,
            timeout=args.timeout,
            max_mem_bytes=max_mem_bytes,
            max_failures=args.max_failures,
            repro_payload=repro_payload,
        )
        for target in selected
    ]
    _print_report(summaries, seed=args.seed)
    return 1 if any(item.failures for item in summaries) else 0


if __name__ == "__main__":
    raise SystemExit(main())

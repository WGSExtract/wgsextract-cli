"""Shared streaming FASTA, BED, and bcftools query helpers for ``core.raw``."""

from __future__ import annotations

import datetime
import gzip
import io
import subprocess
import tempfile
import zlib
from collections.abc import Collection, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import IO, TYPE_CHECKING, BinaryIO

from wgsextract_cli.core.online_only import (
    fasta_body_read,
    indexed_fasta_read,
    may_read,
    reference_read,
)
from wgsextract_cli.core.paths import dataless_read_refused
from wgsextract_cli.core.utils import WGSExtractError, popen, run_command
from wgsextract_cli.core.variant_files import match_chromosome_name

from .bfa import (
    BFA_MAGIC,
    decode_bfa_to_ascii,
    is_bfa_file,
    is_bfa_magic,
    iter_bfa_file,
    peek_bfa_header,
)
from .consensus_codes import (
    CONSENSUS_FASTA_FORMAT_VERSION,
    FastaHeader,
    encode_insertion_pair,
    parse_fasta_header,
    parse_insertion_anchor,
)

if TYPE_CHECKING:
    from wgsextract_cli.core.ref_library.assets import ReferenceProbe

_WRAP_WIDTH = 80


@dataclass(frozen=True)
class InsertionContig:
    """Validated insertion contig sequence and optional explicit allele metadata."""

    seq: str
    alleles: tuple[str, str] | None = None
    anchor_alleles: tuple[str, str] | None = None


@contextmanager
def open_text_maybe_gz(path: str | Path, *, sample: bool = False) -> Iterator[IO[str]]:
    """Open plain or gzipped/bgzipped UTF-8 sequence text."""
    target = Path(path)
    with fasta_body_read(target, sample=sample):
        with target.open("rb") as probe:
            magic = probe.read(2)
        if magic == b"\x1f\x8b":
            with gzip.open(target, "rt", encoding="utf-8", errors="replace") as stream:
                yield stream
        else:
            with target.open("r", encoding="utf-8", errors="replace") as stream:
                yield stream


def write_wrapped_sequence(
    stream: IO[str], seq_bytes: bytes | bytearray | memoryview | str
) -> None:
    """Write a FASTA sequence wrapped to 80 characters per line."""
    n = len(seq_bytes)
    if n == 0:
        return
    if n < 1600:
        if isinstance(seq_bytes, (bytes, bytearray)):
            text = seq_bytes.decode("ascii")
        elif isinstance(seq_bytes, memoryview):
            text = seq_bytes.tobytes().decode("ascii")
        else:
            text = seq_bytes
        lines = [
            text[offset : offset + _WRAP_WIDTH] for offset in range(0, n, _WRAP_WIDTH)
        ]
        stream.write("\n".join(lines) + "\n")
        return
    if isinstance(seq_bytes, str):
        try:
            raw: bytes | bytearray | memoryview = seq_bytes.encode("ascii")
        except UnicodeEncodeError:
            lines = [
                seq_bytes[offset : offset + _WRAP_WIDTH]
                for offset in range(0, n, _WRAP_WIDTH)
            ]
            stream.write("\n".join(lines) + "\n")
            return
        import numpy as np

        arr = np.frombuffer(raw, dtype=np.uint8)
    elif isinstance(seq_bytes, memoryview):
        import numpy as np

        raw = seq_bytes if seq_bytes.c_contiguous else seq_bytes.tobytes()
        arr = np.frombuffer(raw, dtype=np.uint8)
        if int(arr.max()) > 127:
            bytes(raw).decode("ascii")
    else:
        import numpy as np

        if not seq_bytes.isascii():
            seq_bytes.decode("ascii")
        raw = seq_bytes
        arr = np.frombuffer(raw, dtype=np.uint8)
    chunk_lines = 8192
    chunk_bases = chunk_lines * _WRAP_WIDTH
    full_bases = (n // _WRAP_WIDTH) * _WRAP_WIDTH
    buf = np.empty((chunk_lines, _WRAP_WIDTH + 1), dtype=np.uint8)
    buf[:, _WRAP_WIDTH] = 10  # '\n'
    for start in range(0, full_bases, chunk_bases):
        end = min(full_bases, start + chunk_bases)
        rows = (end - start) // _WRAP_WIDTH
        view = buf[:rows]
        view[:, :_WRAP_WIDTH] = arr[start:end].reshape(rows, _WRAP_WIDTH)
        stream.write(view.tobytes().decode("ascii"))
    if full_bases < n:
        stream.write(bytes(raw[full_bases:]).decode("ascii") + "\n")


def default_fasta_metadata(
    sample_name: str,
    reference_code: str | None,
    extra: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build standard GenBank-style header modifiers for the first ``.cfa`` contig."""
    today = datetime.date.today().strftime("%Y-%b-%d").upper()
    meta: dict[str, str] = {"name": sample_name, "assembly_date": today}
    if reference_code:
        meta["reference"] = reference_code
    meta["assembly_type"] = "diploid"
    meta["organism"] = "Homo sapiens"
    meta["format"] = CONSENSUS_FASTA_FORMAT_VERSION
    if extra:
        for key, value in extra.items():
            if value:
                meta[key] = value
    return meta


def merge_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Return sorted, merged disjoint half-open intervals."""
    merged: list[tuple[int, int]] = []
    for start0, end0 in sorted(intervals):
        if merged and start0 <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end0))
        else:
            merged.append((start0, end0))
    return merged


def iter_reference_fasta(ref_path: str) -> Iterator[tuple[str, bytes]]:
    """Yield ``(contig_name, uppercase_ascii_bytes)`` in reference FASTA order."""
    name: str | None = None
    chunks: list[bytes] = []
    with open_text_maybe_gz(ref_path) as handle:
        for line in handle:
            if line.startswith(">"):
                if name is not None:
                    yield name, b"".join(chunks).upper()
                name = line[1:].strip().split()[0]
                chunks = []
            elif name is not None:
                stripped = line.strip()
                if stripped:
                    chunks.append(stripped.encode("ascii"))
    if name is not None:
        yield name, b"".join(chunks).upper()


def fetch_reference_region(ref_path: str, region: str) -> tuple[str, bytes]:
    """Fetch one contig or interval via ``samtools faidx`` as uppercase ASCII bytes."""
    with indexed_fasta_read(ref_path):
        proc = run_command(["samtools", "faidx", ref_path, region], capture_output=True)
    lines = proc.stdout.splitlines()
    if not lines or not lines[0].startswith(">"):
        raise WGSExtractError(f"Could not read region '{region}' from {ref_path}.")
    header_name = lines[0][1:].strip().split()[0]
    seq = "".join(line.strip() for line in lines[1:]).upper().encode("ascii")
    return header_name, seq


def read_mask_bed(
    mask_path: str, ref_contigs: Collection[str]
) -> dict[str, list[tuple[int, int]]]:
    """Read 0-based half-open BED intervals mapped onto reference contig names."""
    intervals: dict[str, list[tuple[int, int]]] = {}
    with open(mask_path, encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped or stripped.startswith(("#", "track", "browser")):
                continue
            parts = stripped.split("\t")
            if len(parts) < 3:
                parts = stripped.split()
            if len(parts) < 3:
                continue
            chrom = match_chromosome_name(parts[0], ref_contigs) or parts[0]
            start = max(0, int(parts[1]))
            end = max(start, int(parts[2]))
            intervals.setdefault(chrom, []).append((start, end))
    return intervals


def detect_format_tags(vcf_path: str) -> set[str]:
    """List FORMAT tag IDs declared in a VCF/gVCF/BCF header."""
    header = run_command(
        ["bcftools", "view", "-h", vcf_path], capture_output=True
    ).stdout
    tags: set[str] = set()
    for line in header.splitlines():
        if line.startswith("##FORMAT=<ID="):
            tags.add(line.split("ID=", 1)[1].split(",", 1)[0].strip())
    return tags


def _parse_int_field(value: str) -> int | None:
    if not value or value == ".":
        return None
    try:
        return int(value)
    except ValueError:
        try:
            return int(float(value))
        except ValueError:
            return None


def query_vcf_records(
    vcf_path: str,
    sample: str | None,
    format_tags: set[str],
    *,
    region: str | None = None,
) -> Iterator[
    tuple[str, int, int, str, str, str, str, int | None, int | None, int | None]
]:
    """Stream parsed VCF/gVCF/BCF records via ``bcftools query``."""
    from wgsextract_cli.core.vcf_samples import sample_file_args

    fmt_parts = [
        "%CHROM",
        "%POS",
        "%END",
        "%REF",
        "%ALT",
        "%FILTER",
        "[%GT,]",
        "[%DP]" if "DP" in format_tags else ".",
        "[%MIN_DP]" if "MIN_DP" in format_tags else ".",
        "[%GQ]" if "GQ" in format_tags else ".",
    ]
    cmd = ["bcftools", "query", "-f", "\t".join(fmt_parts) + "\n"]
    with ExitStack() as stack:
        if sample:
            sample_dir = stack.enter_context(
                tempfile.TemporaryDirectory(prefix="wgse_sample_")
            )
            cmd += sample_file_args(sample_dir, sample)
        if region:
            cmd += ["-r", region]
        cmd.append(vcf_path)

        err = stack.enter_context(tempfile.TemporaryFile())
        proc = popen(cmd, stdout=subprocess.PIPE, stderr=err, text=True)
        assert proc.stdout is not None
        aborted = False
        try:
            for line in proc.stdout:
                parts = line.rstrip("\n").split("\t")
                if len(parts) < 10:
                    continue
                chrom = parts[0]
                pos1 = int(parts[1])
                end1 = int(parts[2]) if parts[2] not in ("", ".") else pos1
                raw_gt = parts[6].rstrip(",")
                if "," in raw_gt:
                    raise WGSExtractError(
                        "Multi-sample VCF query returned multiple genotypes; "
                        "select a single sample."
                    )
                yield (
                    chrom,
                    pos1,
                    end1,
                    parts[3],
                    parts[4],
                    parts[5],
                    raw_gt,
                    _parse_int_field(parts[7]),
                    _parse_int_field(parts[8]),
                    _parse_int_field(parts[9]),
                )
        except BaseException:
            aborted = True
            raise
        finally:
            if proc.stdout:
                proc.stdout.close()
            if aborted and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
        if proc.wait() != 0:
            err.seek(0)
            msg = err.read().decode(errors="replace").strip()[-2000:]
            raise WGSExtractError(f"Reading VCF records failed: {msg}")


def format_bcftools_region(contig: str, span: str = "") -> str:
    """Format a ``bcftools -r`` region, bracing contigs containing ``:`` or ``,``."""
    safe = f"{{{contig}}}" if (":" in contig or "," in contig) else contig
    return f"{safe}:{span}" if span else safe


def parse_region_spec(
    name: str,
    *,
    known_contigs: set[str] | None = None,
    strict: bool = True,
) -> tuple[str, int, int | None]:
    """Parse ``chr1``, ``chr1:100-500``, or ``chr1:500`` with colon-contig awareness.

    Contig names containing colons (e.g. ``hs38DH`` HLA contigs like
    ``HLA-A*01:01:01:01``) are matched whole against ``known_contigs`` first, and
    interval suffixes are split on the *rightmost* colon.
    """
    from wgsextract_cli.core.region_selection import (
        InvalidRegionBounds,
        region_coordinates,
    )

    if known_contigs and name in known_contigs:
        return name, 1, None
    try:
        chrom, start, end = region_coordinates(name)
    except InvalidRegionBounds as exc:
        raise WGSExtractError(str(exc)) from exc
    except ValueError as exc:
        if not strict:
            return name, 1, None
        raise WGSExtractError(f"Malformed region specification '{name}'.") from exc
    if not strict and chrom != name and "-" not in name.rpartition(":")[2]:
        # A legacy FASTA header can name a slice starting at this offset.
        if known_contigs and chrom not in known_contigs:
            return name, 1, None
        return chrom, start, None
    return chrom, start, end


def sanitize_vcf_sample(name: str) -> str:
    """Reject or sanitize VCF sample IDs so column headers stay VCFv4.2-valid."""
    cleaned = name.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        raise WGSExtractError(
            f"Invalid VCF sample name {name!r}: sample names must be non-empty and "
            "contain no whitespace, tabs, or newlines."
        )
    return cleaned


def sanitize_vcf_header_value(value: str) -> str:
    """Keep structured VCF header values single-line and delimiter-safe."""
    return (
        value.replace("\r", " ")
        .replace("\n", " ")
        .replace("\t", " ")
        .replace(",", "_")
        .replace(">", "_")
        .replace("<", "_")
        .replace('"', "_")
        .replace("=", "_")
    )


def _parse_first_header_chunk(chunk: str) -> FastaHeader | None:
    for line in chunk.splitlines():
        if line.startswith(">"):
            return parse_fasta_header(line)
        if line.strip():
            # Non-empty content before any '>' means this is not a FASTA header.
            return None
    return None


def peek_cfa_header(
    fasta_path: str | Path, *, max_bytes: int = 8192, sample: bool = True
) -> FastaHeader | None:
    """Read the first header from a plain/gzipped ``.cfa`` or ``.bfa`` file (bounded)."""
    if not may_read(fasta_path):
        return None
    if is_bfa_file(fasta_path, sample=sample):
        return peek_bfa_header(fasta_path, sample=sample)
    try:
        with open_text_maybe_gz(fasta_path, sample=sample) as handle:
            chunk = handle.read(max_bytes)
    except (OSError, EOFError, gzip.BadGzipFile, zlib.error) as error:
        if dataless_read_refused(error):
            raise
        return None
    return _parse_first_header_chunk(chunk)


def peek_cfa_header_stream(
    stream: BinaryIO, *, max_bytes: int = 8192
) -> FastaHeader | None:
    """Bounded ``peek_cfa_header`` from an already-open binary stream."""
    try:
        stream.seek(0)
        magic = stream.read(4)
        stream.seek(0)
        if is_bfa_magic(magic):
            from .bfa import _read_first_header_from_stream

            return _read_first_header_from_stream(stream)
        if magic[:2] == b"\x1f\x8b":
            with gzip.GzipFile(fileobj=stream, mode="rb") as gz:
                raw = gz.read(max_bytes)
            if len(raw) >= 4 and raw[:4] == BFA_MAGIC:
                from .bfa import _read_first_header_from_stream

                return _read_first_header_from_stream(io.BytesIO(raw))
        else:
            raw = stream.read(max_bytes)
        chunk = raw.decode("utf-8", errors="replace")
    except (
        OSError,
        EOFError,
        gzip.BadGzipFile,
        zlib.error,
        io.UnsupportedOperation,
    ) as error:
        if dataless_read_refused(error):
            raise
        return None
    finally:
        try:
            stream.seek(0)
        except (OSError, io.UnsupportedOperation) as error:
            if isinstance(error, OSError) and dataless_read_refused(error):
                raise
    return _parse_first_header_chunk(chunk)


def peek_cfa_header_metadata(fasta_path: str | Path) -> dict[str, str]:
    """Read ``[key=value]`` modifiers from the first header of a ``.cfa``/``.bfa`` file."""
    header = peek_cfa_header(fasta_path)
    return dict(header.modifiers) if header is not None else {}


def resolve_ref_for_cfa(
    ref_arg: Path | None, input_fasta: str, *, probe: ReferenceProbe | None = None
) -> str | None:
    """Resolve ``--ref`` for cFASTA using the header's ``[reference=...]`` when needed."""
    from wgsextract_cli.core.ref_library.assets import (
        input_stem,
        reference_fasta_candidates,
        reference_genomes_dir,
    )
    from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary

    if ref_arg is not None and ref_arg.is_file():
        return str(ref_arg)
    meta = peek_cfa_header_metadata(input_fasta) if Path(input_fasta).is_file() else {}
    ref_code = meta.get("reference", "").strip()
    lib = ReferenceLibrary(ref_arg, None, probe=probe)
    if ref_code and lib.root and Path(lib.root).is_dir():
        ref_dir = Path(lib.root)
        genomes_dir = Path(reference_genomes_dir(ref_dir))
        search_dirs = list(dict.fromkeys([ref_dir, genomes_dir, ref_dir / "genomes"]))
        code_l = ref_code.lower()
        for folder in search_dirs:
            for candidate in reference_fasta_candidates(folder, probe=probe):
                low = Path(candidate).name.lower()
                if not low.endswith(
                    (".fa", ".fa.gz", ".fna", ".fna.gz", ".fasta", ".fasta.gz")
                ):
                    continue
                if input_stem(candidate).lower() == code_l:
                    return candidate
    return lib.fasta


def write_gvcf_header(
    out_stream: IO[str],
    fasta_path: str,
    ref_lengths: Mapping[str, int],
    sample_name: str,
) -> None:
    """Write a standard VCFv4.2 gVCF header for ``consensus to-gvcf``."""
    safe_source = sanitize_vcf_header_value(Path(fasta_path).name)
    out_stream.write("##fileformat=VCFv4.2\n")
    out_stream.write("##source=wgsextract-raw-from-fasta\n")
    out_stream.write(
        f"##wgseConsensusFasta=<version={CONSENSUS_FASTA_FORMAT_VERSION},"
        f"source={safe_source}>\n"
    )
    out_stream.write("##GVCFBlock0-99=minGQ=0(inclusive),maxGQ=99(exclusive)\n")
    out_stream.write(
        '##ALT=<ID=NON_REF,Description="Represents any possible alternative allele at this location">\n'
    )
    out_stream.write('##FILTER=<ID=PASS,Description="All filters passed">\n')
    out_stream.write(
        '##INFO=<ID=END,Number=1,Type=Integer,Description="Stop position of the interval">\n'
    )
    out_stream.write('##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n')
    for contig_name, contig_len in ref_lengths.items():
        out_stream.write(f"##contig=<ID={contig_name},length={contig_len}>\n")
    out_stream.write(
        f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{sample_name}\n"
    )


def reference_contig_lengths(ref_path: str) -> dict[str, int]:
    fai = Path(ref_path + ".fai")
    if not fai.is_file():
        from wgsextract_cli.core.fasta_index import build_fasta_indexes

        with reference_read(ref_path):
            build_fasta_indexes(ref_path)
    with reference_read(fai):
        rows = fai.read_text(encoding="utf-8").splitlines()
    lengths: dict[str, int] = {}
    for line in rows:
        if line.strip():
            parts = line.split("\t")
            lengths[parts[0]] = int(parts[1])
    return lengths


def fetch_ref_seq_str(ref_path: str, target: str) -> str:
    _, seq = fetch_reference_region(ref_path, target)
    return seq.decode("ascii")


def parse_declared_ln(header: FastaHeader, actual_len: int, *, kind: str) -> None:
    declared = header.modifiers.get("LN")
    if declared is None:
        return
    try:
        expected = int(declared)
    except ValueError as exc:
        raise WGSExtractError(
            f"Invalid LN modifier {declared!r} on {kind} '{header.name}'."
        ) from exc
    if expected != actual_len:
        raise WGSExtractError(
            f"Length mismatch on {kind} '{header.name}': "
            f"header declares LN={expected}, sequence has {actual_len} bp."
        )


def build_insertion_contig(header: FastaHeader, seq: str) -> InsertionContig:
    """Validate and construct an :class:`InsertionContig` from header + sequence."""
    parse_declared_ln(header, len(seq), kind="insertion contig")
    alleles: tuple[str, str] | None = None
    anchor_alleles: tuple[str, str] | None = None
    if raw_anchor := header.modifiers.get("anchor_alleles"):
        parts = raw_anchor.split(",")
        if len(parts) != 2:
            raise WGSExtractError(
                f"Malformed [anchor_alleles={raw_anchor}] on insertion contig '{header.name}'."
            )
        p1, p2 = parts[0].strip().upper(), parts[1].strip().upper()
        if (
            not p1
            or not p2
            or p1[0] not in "ACGT-"
            or p2[0] not in "ACGT-"
            or not all(ch in "ACGT" for ch in p1[1:] + p2[1:])
        ):
            raise WGSExtractError(
                f"Malformed [anchor_alleles={raw_anchor}] on insertion contig '{header.name}'."
            )
        if encode_insertion_pair(p1[1:], p2[1:]) != seq:
            raise WGSExtractError(
                f"Modifier [anchor_alleles={raw_anchor}] on insertion contig '{header.name}' "
                f"does not match sequence '{seq}'."
            )
        anchor_alleles = (p1, p2)
    elif raw_alleles := header.modifiers.get("alleles"):
        parts = raw_alleles.split(",")
        if len(parts) != 2:
            raise WGSExtractError(
                f"Malformed [alleles={raw_alleles}] on insertion contig '{header.name}'."
            )
        a1, a2 = parts[0].strip().upper(), parts[1].strip().upper()
        if not all(ch in "ACGT" for ch in a1 + a2):
            raise WGSExtractError(
                f"Malformed [alleles={raw_alleles}] on insertion contig '{header.name}'."
            )
        if encode_insertion_pair(a1, a2) != seq:
            raise WGSExtractError(
                f"Modifier [alleles={raw_alleles}] on insertion contig '{header.name}' "
                f"does not match sequence '{seq}'."
            )
        alleles = (a1, a2) if len(a1) >= len(a2) else (a2, a1)
    return InsertionContig(seq=seq, alleles=alleles, anchor_alleles=anchor_alleles)


def _finalize_insertion(
    anchor: tuple[str, int],
    header: FastaHeader,
    chunks: list[str],
    insertions: dict[tuple[str, int], InsertionContig],
) -> None:
    insertions[anchor] = build_insertion_contig(header, "".join(chunks))


def scan_insertions_and_metadata(
    fasta_path: str, ref_contig_names: set[str], *, sample: bool = True
) -> tuple[dict[tuple[str, int], InsertionContig], dict[str, str], list[FastaHeader]]:
    """Pass 1: collect insertion contigs and headers without storing chromosome bases."""
    insertions: dict[tuple[str, int], InsertionContig] = {}
    first_metadata: dict[str, str] = {}
    main_headers: list[FastaHeader] = []
    known_names = set(ref_contig_names)

    if is_bfa_file(fasta_path, sample=sample):
        for header, seq_bytes in iter_bfa_file(fasta_path, sample=sample):
            if not first_metadata and not main_headers:
                first_metadata = dict(header.modifiers)
            anchor = parse_insertion_anchor(header, known_names)
            if anchor is not None:
                seq_str = decode_bfa_to_ascii(seq_bytes).decode("ascii")
                insertions[anchor] = build_insertion_contig(header, seq_str)
            else:
                base_chrom, _, _ = parse_region_spec(
                    header.name, known_contigs=known_names, strict=False
                )
                known_names.add(base_chrom)
                known_names.add(header.name)
                main_headers.append(header)
        return insertions, first_metadata, main_headers

    active_ins: tuple[tuple[str, int], FastaHeader] | None = None
    chunks: list[str] = []

    with open_text_maybe_gz(fasta_path, sample=sample) as handle:
        for line in handle:
            if line.startswith(">"):
                if active_ins is not None:
                    _finalize_insertion(
                        active_ins[0], active_ins[1], chunks, insertions
                    )
                    active_ins = None
                    chunks = []
                header = parse_fasta_header(line)
                if not first_metadata and not main_headers:
                    first_metadata = dict(header.modifiers)
                anchor = parse_insertion_anchor(header, known_names)
                if anchor is not None:
                    active_ins = (anchor, header)
                    chunks = []
                else:
                    base_chrom, _, _ = parse_region_spec(
                        header.name, known_contigs=known_names, strict=False
                    )
                    known_names.add(base_chrom)
                    known_names.add(header.name)
                    main_headers.append(header)
            elif active_ins is not None:
                stripped = line.strip()
                if stripped:
                    chunks.append(stripped)
        if active_ins is not None:
            _finalize_insertion(active_ins[0], active_ins[1], chunks, insertions)

    return insertions, first_metadata, main_headers


def iter_main_sequences(
    fasta_path: str, ref_contig_names: set[str], *, sample: bool = True
) -> Iterator[tuple[FastaHeader, str]]:
    """Pass 2: yield ``(header, sequence)`` for each non-insertion contig."""
    known_names = set(ref_contig_names)
    if is_bfa_file(fasta_path, sample=sample):
        for header, seq_bytes in iter_bfa_file(fasta_path, sample=sample):
            if parse_insertion_anchor(header, known_names) is None:
                base_chrom, _, _ = parse_region_spec(
                    header.name, known_contigs=known_names, strict=False
                )
                known_names.add(base_chrom)
                known_names.add(header.name)
                yield header, decode_bfa_to_ascii(seq_bytes).decode("ascii")
        return

    current_header: FastaHeader | None = None
    chunks: list[str] = []

    with open_text_maybe_gz(fasta_path, sample=sample) as handle:
        for line in handle:
            if line.startswith(">"):
                if current_header is not None:
                    yield current_header, "".join(chunks)
                    current_header = None
                    chunks = []
                header = parse_fasta_header(line)
                if parse_insertion_anchor(header, known_names) is None:
                    base_chrom, _, _ = parse_region_spec(
                        header.name, known_contigs=known_names, strict=False
                    )
                    known_names.add(base_chrom)
                    known_names.add(header.name)
                    current_header = header
                    chunks = []
            elif current_header is not None:
                stripped = line.strip()
                if stripped:
                    chunks.append(stripped)
        if current_header is not None:
            yield current_header, "".join(chunks)

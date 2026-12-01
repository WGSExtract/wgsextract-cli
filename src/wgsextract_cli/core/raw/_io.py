"""Shared streaming FASTA, BED, and bcftools query helpers for ``core.raw``."""

from __future__ import annotations

import gzip
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import IO

from wgsextract_cli.core.utils import WGSExtractError, popen, run_command
from wgsextract_cli.core.variant_files import match_chromosome_name


def open_text_maybe_gz(path: str | Path) -> IO[str]:
    """Open plain or gzipped/bgzipped ASCII sequence text."""
    target = Path(path)
    with target.open("rb") as probe:
        magic = probe.read(2)
    if magic == b"\x1f\x8b":
        return gzip.open(target, "rt", encoding="ascii", errors="replace")
    return target.open("r", encoding="ascii", errors="replace")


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
    proc = run_command(["samtools", "faidx", ref_path, region], capture_output=True)
    lines = proc.stdout.splitlines()
    if not lines or not lines[0].startswith(">"):
        raise WGSExtractError(f"Could not read region '{region}' from {ref_path}.")
    header_name = lines[0][1:].strip().split()[0]
    seq = "".join(line.strip() for line in lines[1:]).upper().encode("ascii")
    return header_name, seq


def read_mask_bed(
    mask_path: str, ref_contigs: list[str]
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
    fmt_parts = [
        "%CHROM",
        "%POS",
        "%END",
        "%REF",
        "%ALT",
        "%FILTER",
        "[%GT]",
        "[%DP]" if "DP" in format_tags else ".",
        "[%MIN_DP]" if "MIN_DP" in format_tags else ".",
        "[%GQ]" if "GQ" in format_tags else ".",
    ]
    cmd = ["bcftools", "query", "-f", "\t".join(fmt_parts) + "\n"]
    if sample:
        cmd += ["-s", sample]
    if region:
        cmd += ["-r", region]
    cmd.append(vcf_path)

    with tempfile.TemporaryFile() as err:
        proc = popen(cmd, stdout=subprocess.PIPE, stderr=err, text=True)
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                parts = line.rstrip("\n").split("\t")
                if len(parts) < 10:
                    continue
                chrom = parts[0]
                pos1 = int(parts[1])
                end1 = int(parts[2]) if parts[2] not in ("", ".") else pos1
                yield (
                    chrom,
                    pos1,
                    end1,
                    parts[3],
                    parts[4],
                    parts[5],
                    parts[6],
                    _parse_int_field(parts[7]),
                    _parse_int_field(parts[8]),
                    _parse_int_field(parts[9]),
                )
        finally:
            if proc.stdout:
                proc.stdout.close()
        if proc.wait() != 0:
            err.seek(0)
            msg = err.read().decode(errors="replace").strip()[-2000:]
            raise WGSExtractError(f"Reading VCF records failed: {msg}")

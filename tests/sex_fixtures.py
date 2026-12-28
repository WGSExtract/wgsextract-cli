"""Distributed synthetic reads on unequal, human-sized chromosome headers."""

from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
from collections.abc import Iterable
from functools import cache
from pathlib import Path

from tests.prepared_data import cacheable_tool, copy_prepared, prepared_files
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.utils import popen, run_command

_LENGTHS = {
    "GRCh37": {"7": 159345973, "19": 58617616, "X": 155270560, "Y": 59373566},
    "GRCh38": {"7": 159345973, "19": 58617616, "X": 156040895, "Y": 57227415},
}
# Independently specified non-PAR (Y: before Yq12) locations, in SAM coordinates.
_NONPAR = {
    "GRCh37": {"X": (2699521, 154931043), "Y": (2649521, 28819361)},
    "GRCh38": {"X": (2781480, 155701382), "Y": (2781480, 26673214)},
}
_SEQ = "A" * 100
_QUAL = "I" * 100


@cache
def _module_digest() -> bytes:
    return hashlib.sha256(Path(__file__).read_bytes()).digest()


def _read(chrom: str, pos: int, name: str, flags: int = 0) -> str:
    return (
        f"A00123:8:HABCDEFXX:2:{chrom}:{name}\t{flags}\tchr{chrom}"
        f"\t{pos}\t60\t100M\t*\t0\t0\t{_SEQ}\t{_QUAL}\tRG:Z:r\n"
    )


def _header(build: str) -> list[str]:
    rows = ["@HD\tVN:1.6\tSO:coordinate"]
    rows.extend(f"@SQ\tSN:chr{c}\tLN:{n}" for c, n in _LENGTHS[build].items())
    rows.append("@RG\tID:r\tSM:S")
    return rows


def _stream_sorted_alignment(
    samtools: str,
    build: str,
    records: Iterable[str],
    output: Path,
    *,
    cram: bool,
) -> None:
    """Encode coordinate-sorted SAM records directly to an indexed BAM or CRAM."""
    output.parent.mkdir(parents=True, exist_ok=True)
    cmd = (
        [
            samtools,
            "view",
            "-C",
            "-O",
            "cram,no_ref",
            "-@",
            "2",
            "-o",
            str(output),
            "-",
        ]
        if cram
        else [samtools, "view", "-b", "-@", "2", "-o", str(output), "-"]
    )
    with tempfile.TemporaryFile() as stderr_file:
        proc = popen(cmd, stdin=subprocess.PIPE, stderr=stderr_file)
        assert proc.stdin is not None
        try:
            proc.stdin.write(("\n".join(_header(build)) + "\n").encode("ascii"))
            batch: list[str] = []
            for record in records:
                batch.append(record)
                if len(batch) >= 8_192:
                    proc.stdin.write("".join(batch).encode("ascii"))
                    batch.clear()
            if batch:
                proc.stdin.write("".join(batch).encode("ascii"))
        finally:
            close_error: OSError | None = None
            try:
                proc.stdin.close()
            except OSError as error:
                close_error = error
            rc = proc.wait()
            stderr_file.seek(0)
            stderr = stderr_file.read().decode("utf-8", "replace")
            if rc != 0:
                raise RuntimeError(f"samtools view failed ({rc}): {stderr}")
            if close_error is not None:
                raise close_error
    run_command([samtools, "index", "-@", "2", str(output)])


def _distributed_records(
    *,
    x_depth: int,
    y_depth: int,
    auto_depth: int,
    build: str,
    narrow_x: bool,
    par_only: bool,
    extra_flags: int,
) -> Iterable[str]:
    lengths, intervals = _LENGTHS[build], _NONPAR[build]
    for chrom, depth in (
        ("7", auto_depth),
        ("19", auto_depth),
        ("X", x_depth),
        ("Y", y_depth),
    ):
        if depth <= 0:
            continue
        lo, hi = intervals.get(chrom, (1, lengths[chrom]))
        starts = [lo + (hi - lo + 1 - 10_000) * i // 10 for i in (1, 3, 5, 7, 9)]
        if par_only and chrom in {"X", "Y"}:
            par2 = (
                (154931044 if chrom == "X" else 59034050)
                if build == "GRCh37"
                else (155701383 if chrom == "X" else 56887903)
            )
            starts = [lo - 10_000, par2]
        for window in starts:
            for offset in range(0, 100 if narrow_x and chrom == "X" else 10_000, 100):
                for copy in range(depth):
                    yield _read(
                        chrom,
                        window + offset,
                        f"{window}:{offset + copy}",
                        extra_flags,
                    )


def distributed_alignment(
    path: Path,
    *,
    x_depth: int = 2,
    y_depth: int = 2,
    auto_depth: int = 4,
    build: str = "GRCh38",
    narrow_x: bool = False,
    par_only: bool = False,
    extra_flags: int = 0,
) -> str:
    samtools = get_tool_path("samtools")
    assert samtools is not None
    spec = {
        "kind": "distributed_alignment",
        "x_depth": x_depth,
        "y_depth": y_depth,
        "auto_depth": auto_depth,
        "build": build,
        "narrow_x": narrow_x,
        "par_only": par_only,
        "extra_flags": extra_flags,
    }

    def _produce(dest: Path) -> None:
        _stream_sorted_alignment(
            samtools,
            build,
            _distributed_records(
                x_depth=x_depth,
                y_depth=y_depth,
                auto_depth=auto_depth,
                build=build,
                narrow_x=narrow_x,
                par_only=par_only,
                extra_flags=extra_flags,
            ),
            dest,
            cram=False,
        )

    if not cacheable_tool(samtools):
        _produce(path)
        return str(path)

    def build_cached(root: Path) -> None:
        _produce(root / "s.bam")

    key = _module_digest() + json.dumps(spec, sort_keys=True).encode("utf-8")
    root = prepared_files(key, samtools, ("s.bam", "s.bam.bai"), build_cached)
    copy_prepared(root / "s.bam", path)
    copy_prepared(root / "s.bam.bai", Path(f"{path}.bai"))
    return str(path)


def _low_pass_records(
    *,
    x_spacing: int,
    y_spacing: int,
    auto_spacing: int,
    build: str,
    capture_like: bool,
    stacked: int,
) -> Iterable[str]:
    lengths, intervals = _LENGTHS[build], _NONPAR[build]
    for chrom, spacing in (
        ("7", auto_spacing),
        ("19", auto_spacing),
        ("X", x_spacing),
        ("Y", y_spacing),
    ):
        if not spacing:
            continue
        lo, hi = intervals.get(chrom, (1, lengths[chrom]))
        for p in range(lo, hi - 100, spacing):
            if capture_like and p // 500_000 % 2 != 0:
                continue
            for copy in range(stacked):
                yield _read(chrom, p, f"{p}:{copy}")


def low_pass_alignment(
    path: Path,
    *,
    x_spacing: int,
    y_spacing: int,
    auto_spacing: int = 4_000,
    build: str = "GRCh38",
    cram: bool = False,
    capture_like: bool = False,
    stacked: int = 1,
) -> str:
    """Whole-chromosome low-pass reads: one read every `*_spacing` bases (0 for
    none) along chr7, chr19 and non-PAR X/Y, about 0.025x at 4 kb.
    `capture_like` keeps reads only in alternate 500 kb blocks; `stacked`
    piles that many reads on each position, as on a narrow capture target."""
    samtools = get_tool_path("samtools")
    assert samtools is not None
    ext = ".cram" if cram else ".bam"
    idx_ext = ".crai" if cram else ".bai"
    out = path.with_suffix(ext)
    spec = {
        "kind": "low_pass_alignment",
        "x_spacing": x_spacing,
        "y_spacing": y_spacing,
        "auto_spacing": auto_spacing,
        "build": build,
        "cram": cram,
        "capture_like": capture_like,
        "stacked": stacked,
    }

    def _produce(dest: Path) -> None:
        _stream_sorted_alignment(
            samtools,
            build,
            _low_pass_records(
                x_spacing=x_spacing,
                y_spacing=y_spacing,
                auto_spacing=auto_spacing,
                build=build,
                capture_like=capture_like,
                stacked=stacked,
            ),
            dest,
            cram=cram,
        )

    if not cacheable_tool(samtools):
        _produce(out)
        return str(out)

    name = f"s{ext}"
    idx_name = f"s{ext}{idx_ext}"

    def build_cached(root: Path) -> None:
        _produce(root / name)

    key = _module_digest() + json.dumps(spec, sort_keys=True).encode("utf-8")
    root = prepared_files(key, samtools, (name, idx_name), build_cached)
    copy_prepared(root / name, out)
    copy_prepared(root / idx_name, Path(f"{out}{idx_ext}"))
    return str(out)

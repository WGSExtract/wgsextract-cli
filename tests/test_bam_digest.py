"""Focused tests for native multi-threaded BAM/CRAM digest, single-pass conversion evidence, and threaded indexing (#2641)."""

from __future__ import annotations

import gzip
import hashlib
import os
import shlex
import stat
import subprocess
import sys
from pathlib import Path
from typing import IO, Any

import pytest

from tests.htslib_helpers import needs_htslib, write_fasta
from wgsextract_cli import api
from wgsextract_cli.api._runtime import execute
from wgsextract_cli.api._specs._server_reads import (
    RemoveSourceParams,
    VerifyConversionParams,
)
from wgsextract_cli.commands.reads import files as bam_module
from wgsextract_cli.core import (
    conversion_evidence,
    conversion_verification,
    execution_context,
    read_scope,
)
from wgsextract_cli.core.alignment import bam_digest
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.errors import CodedError, WGSExtractError
from wgsextract_cli.core.result_files import (
    FINGERPRINT_PREFIX,
    FULL_FINGERPRINT_LIMIT,
    fingerprint,
)
from wgsextract_cli.core.utils import run_command

pytestmark = needs_htslib


def _optional_pysam() -> Any:
    try:
        import pysam
    except ImportError:
        return None
    return pysam


def _write_indexed_fasta(path: Path, contig: str, bases: str) -> Path:
    if _optional_pysam() is None:
        return write_fasta(path, {contig: bases})
    header = f">{contig}\n".encode("ascii")
    seq = bases.encode("ascii")
    path.write_bytes(header + seq + b"\n")
    Path(f"{path}.fai").write_bytes(
        f"{contig}\t{len(seq)}\t{len(header)}\t{len(seq)}\t{len(seq) + 1}\n".encode(
            "ascii"
        )
    )
    return path


def _write_bam(lines: list[str], bam_path: Path, *, index: bool = True) -> Path:
    sam = bam_path.with_suffix(".sam")
    sam.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
    pysam_mod = _optional_pysam()
    if pysam_mod is None:
        if index:
            run_command(["samtools", "sort", "-o", str(bam_path), str(sam)])
            run_command(["samtools", "index", str(bam_path)])
            return bam_path
        run_command(["samtools", "view", "-bh", "-o", str(bam_path), str(sam)])
        return bam_path
    with (
        pysam_mod.AlignmentFile(str(sam), "r") as src,
        pysam_mod.AlignmentFile(str(bam_path), "wb", template=src) as dst,
    ):
        for record in src:
            dst.write(record)
    if index:
        pysam_mod.index(str(bam_path))
    return bam_path


def _bam_to_cram(
    bam: Path,
    ref: Path,
    cram: Path,
    *,
    write_index: bool = False,
    version: str | None = None,
    store_tags: bool = False,
) -> None:
    args = ["-Ch" if write_index else "-C"]
    if write_index:
        args.append("--write-index")
    if version is not None:
        args.extend(["--output-fmt-option", f"version={version}"])
    if store_tags:
        args.extend(
            [
                "--output-fmt-option",
                "store_md=1",
                "--output-fmt-option",
                "store_nm=1",
            ]
        )
    output_arg = f"{cram}##idx##{cram}.crai" if write_index else str(cram)
    args.extend(["-T", str(ref), "-o", output_arg, str(bam)])
    pysam_mod = _optional_pysam()
    if pysam_mod is not None:
        pysam_mod.view(*args, catch_stdout=False)
        return
    run_command(["samtools", "view", *args])


def _make_alignment(
    root: Path, records: list[str], name: str = "reads"
) -> tuple[Path, Path]:
    bases = "ACGT" * 100
    ref = root / "ref.fa"
    if not ref.exists():
        _write_indexed_fasta(ref, "chr1", bases)
    m5 = hashlib.md5(bases.encode(), usedforsecurity=False).hexdigest()
    bam = _write_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            f"@SQ\tSN:chr1\tLN:400\tM5:{m5}",
            "@RG\tID:g1\tSM:sample\tPL:ILLUMINA",
            *records,
        ],
        root / f"{name}.bam",
    )
    return bam, ref


def test_2641_native_digest_preserves_float_precision_order_and_stored_tags(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    r1 = "r1\t0\tchr1\t1\t60\t4M\t*\t0\t0\tACGT\tIIII\tRG:Z:g1\tMD:Z:4\tNM:i:0"
    r2 = (
        "r2\t1024\tchr1\t9\t40\t4M\t*\t0\t0\tACGT\tHHHH\tRG:Z:g1"
        "\tfx:f:0.50000006\tbt:B:f,0.49999997,0.50000006"
    )
    r3 = "r3\t4\t*\t0\t0\t*\t*\t0\t0\tACGT\tHHHH\tRG:Z:g1"
    bam, ref = _make_alignment(root, [r1, r2, r3], "base")
    cram = root / "base.cram"
    _bam_to_cram(bam, ref, cram, version="3.0", store_tags=True)

    bam_dig, bam_counts = bam_digest.decoded_bam_digest(bam, None, threads=2)
    cram_dig, cram_counts = bam_digest.decoded_bam_digest(
        cram, ref, stored_tags=True, threads=2
    )
    assert (bam_dig, bam_counts) == (cram_dig, cram_counts)
    assert dict(bam_counts) == {0: 1, 4: 1, 1024: 1}

    # Float32 precision must not be rounded by %.6g.
    r2_rounded = (
        "r2\t1024\tchr1\t9\t40\t4M\t*\t0\t0\tACGT\tHHHH\tRG:Z:g1"
        "\tfx:f:0.5\tbt:B:f,0.5,0.5"
    )
    rounded_bam, _ = _make_alignment(root, [r1, r2_rounded, r3], "rounded")
    rounded_dig, _ = bam_digest.decoded_bam_digest(rounded_bam, None)
    assert rounded_dig != bam_dig

    # Swapping record order must produce a different digest.
    r2_same_pos = "r2\t0\tchr1\t1\t60\t4M\t*\t0\t0\tACGT\tHHHH\tRG:Z:g1\tMD:Z:4\tNM:i:0"
    ordered_a, _ = _make_alignment(root, [r1, r2_same_pos], "ord_a")
    ordered_b, _ = _make_alignment(root, [r2_same_pos, r1], "ord_b")
    assert (
        bam_digest.decoded_bam_digest(ordered_a, None)[0]
        != bam_digest.decoded_bam_digest(ordered_b, None)[0]
    )

    # CRAM without stored_tags=True synthesizes MD/NM on reads lacking them; stored_tags=True keeps stored tags only.
    no_md_bam, _ = _make_alignment(
        root, ["r1\t0\tchr1\t1\t60\t4M\t*\t0\t0\tACGT\tIIII\tRG:Z:g1"], "nomd"
    )
    no_md_cram = root / "nomd.cram"
    _bam_to_cram(no_md_bam, ref, no_md_cram, store_tags=True)
    assert (
        bam_digest.decoded_bam_digest(no_md_bam, None)[0]
        == bam_digest.decoded_bam_digest(no_md_cram, ref, stored_tags=True)[0]
    )
    assert (
        bam_digest.decoded_bam_digest(no_md_bam, None)[0]
        != bam_digest.decoded_bam_digest(no_md_cram, ref, stored_tags=False)[0]
    )

    # Empty alignment file verifies cleanly with zero records.
    empty_bam, _ = _make_alignment(root, [], "empty")
    empty_cram = root / "empty.cram"
    _bam_to_cram(empty_bam, ref, empty_cram)
    assert bam_digest.decoded_bam_digest(empty_bam, None) == (
        bam_digest.decoded_bam_digest(empty_cram, ref, stored_tags=True)[0],
        {},
    )


def test_2641_windowed_fingerprint_matches_result_files_across_boundaries(
    tmp_path: Path,
) -> None:
    small = tmp_path / "small.bin"
    small.write_bytes(b"abcdefghij" * 100)
    large = tmp_path / "large.bin"
    # Exceed 3 MiB so all three non-overlapping 1 MiB windows are exercised.
    large_size = FULL_FINGERPRINT_LIMIT + 131_077
    cycle = bytes((i * 37) & 0xFF for i in range(256))
    payload = (cycle * (large_size // 256 + 1))[:large_size]
    large.write_bytes(payload)

    for sample in (small, large):
        expected = fingerprint(sample)
        assert expected is not None
        fast = conversion_evidence.fast_identity(sample)
        assert fast["fingerprint"] == expected
        full = conversion_evidence.identity(sample)
        assert full["fingerprint"] == expected
        assert full["sha256"] == hashlib.sha256(sample.read_bytes()).hexdigest()

        # Verify arbitrary streaming chunk boundaries reproduce the exact wgse-fp1 digest.
        data = sample.read_bytes()
        windows = conversion_evidence.fingerprint_windows(len(data))
        streamed = hashlib.sha256(b"wgse-fp1\0" + str(len(data)).encode() + b"\0")
        step = 300_007
        for offset in range(0, len(data), step):
            conversion_evidence.update_windowed_fingerprint(
                streamed, windows, offset, data[offset : offset + step]
            )
        assert FINGERPRINT_PREFIX + streamed.hexdigest() == expected


def test_2641_conversion_verify_and_remove_avoid_redundant_full_sha_and_thread_indexing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    bam, ref = _make_alignment(
        root,
        [
            "r1\t0\tchr1\t1\t60\t4M\t*\t0\t0\tACGT\tIIII\tRG:Z:g1\tMD:Z:4\tNM:i:0",
            "r2\t4\t*\t0\t0\t*\t*\t0\t0\tACGT\tHHHH\tRG:Z:g1",
        ],
    )

    full_sha_paths: list[Path] = []
    real_identity = conversion_evidence.identity

    def spy_identity(path: Path) -> conversion_evidence.FileIdentity:
        full_sha_paths.append(Path(path))
        return real_identity(path)

    monkeypatch.setattr(conversion_evidence, "identity", spy_identity)
    monkeypatch.setattr(conversion_verification, "identity", spy_identity)

    fast_paths: list[Path] = []
    real_fast = conversion_evidence.fast_identity

    def spy_fast(path: Path) -> conversion_evidence.FileIdentity:
        fast_paths.append(Path(path))
        return real_fast(path)

    monkeypatch.setattr(conversion_evidence, "fast_identity", spy_fast)
    monkeypatch.setattr(conversion_verification, "fast_identity", spy_fast)

    index_calls: list[tuple[Path, str]] = []
    real_run_sam_index = conversion_verification.run_sam_index

    def spy_run_sam_index(
        file: Path | str,
        threads: str = "1",
        *,
        index: Path | str | None = None,
        prefer_sambamba: bool = True,
    ) -> str:
        index_calls.append((Path(file), threads))
        return real_run_sam_index(
            file, threads=threads, index=index, prefer_sambamba=prefer_sambamba
        )

    monkeypatch.setattr(conversion_verification, "run_sam_index", spy_run_sam_index)
    monkeypatch.setattr(bam_module, "run_sam_index", spy_run_sam_index)

    monkeypatch.setitem(settings, "cpu_threads", 4)
    with read_scope.limited_to_folders([root]):
        # 1. Ineligible regional conversion performs zero hashing (neither full SHA nor fast fingerprint).
        with execution_context.bound(server_job=True, compression_threads=4):
            api.reads.convert(
                api.ReadsConvertParams(
                    to="cram",
                    input=bam,
                    ref=ref,
                    outdir=root / "regional",
                    region="chr1",
                    threads=4,
                )
            )
        assert full_sha_paths == []
        assert fast_paths == []
        # run_to_cram writes the index inline via --write-index without calling run_sam_index.
        assert index_calls == []

        # 2. Eligible whole-file reads/convert (cram) uses fast_identity (never full-file SHA-256) and --write-index.
        with execution_context.bound(server_job=True, compression_threads=4):
            conv = api.reads.convert(
                api.ReadsConvertParams(
                    to="cram", input=bam, ref=ref, outdir=root / "cram", threads=4
                )
            )
        assert full_sha_paths == []
        assert len(fast_paths) == 3  # source, output, index
        assert index_calls == []
        cram = Path(conv.outputs[0].path)
        assert Path(f"{cram}.crai").is_file()

        # 3. verify() computes BAM and CRAM SHA-256 in-stream (only index uses standalone identity)
        #    and threads run_sam_index.
        fast_paths.clear()
        with execution_context.bound(
            server_job=True,
            compression_threads=4,
            conversion_evidence=conv.details["conversion"],
        ):
            ver = execute(
                VerifyConversionParams(conversion_job_id="conv-1"),
                lambda req: conversion_verification.verify(req.conversion_job_id),
                write_manifest=False,
            )
        ver_details = ver.details["verification"]
        assert ver_details["status"] == "equivalent"
        assert ver_details["removable"] is True
        assert ver_details["records"] == 2
        assert ver_details["flag_counts"] == {"0": 1, "4": 1}
        assert (
            ver_details["source"][0]["sha256"]
            == hashlib.sha256(bam.read_bytes()).hexdigest()
        )
        assert (
            ver_details["outputs"][0]["sha256"]
            == hashlib.sha256(cram.read_bytes()).hexdigest()
        )
        assert full_sha_paths == [Path(f"{cram}.crai")]
        assert index_calls == [(cram, "4")]

        # 4. remove() checks fast_identity (never full-file SHA-256) before moving the source.
        full_sha_paths.clear()
        with execution_context.bound(
            server_job=True,
            compression_threads=4,
            conversion_evidence=ver_details,
        ):
            rem = execute(
                RemoveSourceParams(verification_job_id="ver-1", confirmed=True),
                lambda req: conversion_verification.remove(
                    req.verification_job_id, confirmed=req.confirmed
                ),
                write_manifest=False,
            )
        assert full_sha_paths == []
        recovery = Path(rem.details["removal"]["recovery_path"])
        assert recovery.is_file() and not bam.exists()
        recovery.rename(bam)
        recovery.parent.rmdir()

        # 5. reads/convert (bam) threads run_sam_index when sambamba is used (or writes index inline).
        index_calls.clear()
        with execution_context.bound(server_job=True, compression_threads=4):
            bam_res = api.reads.convert(
                api.ReadsConvertParams(
                    to="bam", input=cram, ref=ref, outdir=root / "back", threads=4
                )
            )
        out_bam = Path(bam_res.outputs[0].path)
        assert Path(f"{out_bam}.bai").is_file()
        assert full_sha_paths == []
        for _, used_threads in index_calls:
            assert used_threads == "4"


def test_2641_reads_index_passes_threads_to_indexer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    bam, ref = _make_alignment(
        root, ["r1\t0\tchr1\t1\t60\t4M\t*\t0\t0\tACGT\tIIII\tRG:Z:g1"]
    )
    cram = root / "reads.cram"
    _bam_to_cram(bam, ref, cram)
    Path(f"{bam}.bai").unlink()

    commands: list[list[str]] = []
    real_run_command = bam_module.run_command

    def spy_run_command(cmd: list[object], **kwargs: object) -> object:
        commands.append([str(part) for part in cmd])
        return real_run_command(cmd, **kwargs)  # type: ignore[arg-type]

    seen_threads: list[str] = []
    real_sam_index = bam_module.run_sam_index

    def spy_sam_index(
        file: Path | str,
        threads: str = "1",
        *,
        index: Path | str | None = None,
        prefer_sambamba: bool = True,
    ) -> str:
        seen_threads.append(threads)
        return real_sam_index(
            file, threads=threads, index=index, prefer_sambamba=prefer_sambamba
        )

    monkeypatch.setattr(bam_module, "run_command", spy_run_command)
    monkeypatch.setattr(bam_module, "run_sam_index", spy_sam_index)

    monkeypatch.setitem(settings, "cpu_threads", 3)
    api.reads.index(api.ReadsIndexParams(input=bam))
    api.reads.index(api.ReadsIndexParams(input=cram))

    assert seen_threads == ["3"]
    assert any(
        len(cmd) >= 4
        and cmd[0] == "samtools"
        and cmd[1] == "index"
        and "-@" in cmd
        and cmd[cmd.index("-@") + 1] == "2"
        for cmd in commands
    )
    assert Path(f"{bam}.bai").is_file()
    assert Path(f"{cram}.crai").is_file()


def _write_fake_tool(
    root: Path, name: str, python_body: str, *, shell_body: str | None = None
) -> str:
    """Create a cross-platform executable wrapper script (POSIX sh with win32 Python fallback)."""
    if sys.platform != "win32" and shell_body is not None:
        wrapper = root / name
        wrapper.write_text(f"#!/bin/sh\n{shell_body}", encoding="utf-8")
        wrapper.chmod(
            wrapper.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
        )
        return str(wrapper)
    py_script = root / f"{name}.py"
    py_script.write_text(python_body, encoding="utf-8")
    if sys.platform == "win32":
        wrapper = root / f"{name}.cmd"
        wrapper.write_text(
            f'@echo off\r\n"{sys.executable}" "{py_script}" %*\r\n',
            encoding="ascii",
        )
        return str(wrapper)
    wrapper = root / name
    wrapper.write_text(f"#!{sys.executable}\n{python_body}", encoding="utf-8")
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(wrapper)


def test_2641_ordered_16bit_flag_shift_fails_verification(tmp_path: Path) -> None:
    """Moving the 0x400 duplicate bit from read 1 to read 2 keeps the same flag
    histogram and low 8 flag bits, but verification MUST reject it."""
    root = tmp_path.resolve()
    bam_a, ref = _make_alignment(
        root,
        [
            "r1\t1024\tchr1\t1\t60\t4M\t*\t0\t0\tACGT\tIIII\tRG:Z:g1\tMD:Z:4\tNM:i:0",
            "r2\t0\tchr1\t9\t60\t4M\t*\t0\t0\tACGT\tHHHH\tRG:Z:g1\tMD:Z:4\tNM:i:0",
        ],
        "dup_first",
    )
    bam_b, _ = _make_alignment(
        root,
        [
            "r1\t0\tchr1\t1\t60\t4M\t*\t0\t0\tACGT\tIIII\tRG:Z:g1\tMD:Z:4\tNM:i:0",
            "r2\t1024\tchr1\t9\t60\t4M\t*\t0\t0\tACGT\tHHHH\tRG:Z:g1\tMD:Z:4\tNM:i:0",
        ],
        "dup_second",
    )
    dig_a, counts_a = bam_digest.decoded_bam_digest(bam_a, None, threads=2)
    dig_b, counts_b = bam_digest.decoded_bam_digest(bam_b, None, threads=2)
    assert dict(counts_a) == dict(counts_b) == {0: 1, 1024: 1}
    assert dig_a != dig_b

    # All high-byte SAM flags (>= 0x100) must affect decoded_bam_digest.
    base_dig, _ = bam_digest.decoded_bam_digest(
        _make_alignment(
            root,
            ["r1\t0\tchr1\t1\t60\t4M\t*\t0\t0\tACGT\tIIII\tRG:Z:g1"],
            "flag_0",
        )[0],
        None,
    )
    for high_flag in (0x100, 0x200, 0x400, 0x800):
        flagged_bam, _ = _make_alignment(
            root,
            [f"r1\t{high_flag}\tchr1\t1\t60\t4M\t*\t0\t0\tACGT\tIIII\tRG:Z:g1"],
            f"flag_{high_flag}",
        )
        flagged_dig, flagged_counts = bam_digest.decoded_bam_digest(flagged_bam, None)
        assert flagged_dig != base_dig
        assert dict(flagged_counts) == {high_flag: 1}

    # End-to-end conversion_verification.verify() MUST fail when CRAM has shifted 0x400.
    cram_b = root / "dup_second.cram"
    _bam_to_cram(bam_b, ref, cram_b, write_index=True, version="3.0", store_tags=True)
    with read_scope.limited_to_folders([root]):
        evidence: conversion_evidence.ConversionEvidence = {
            "source": [conversion_evidence.fast_identity(bam_a)],
            "outputs": [conversion_evidence.fast_identity(cram_b)],
            "index": conversion_evidence.fast_identity(Path(f"{cram_b}.crai")),
            "reference": str(ref),
            "ineligible": None,
        }
        with execution_context.bound(
            server_job=True,
            compression_threads=2,
            conversion_evidence=evidence,
        ):
            ver = execute(
                VerifyConversionParams(conversion_job_id="conv-dup-shift"),
                lambda req: conversion_verification.verify(req.conversion_job_id),
                check=False,
                write_manifest=False,
            )
    assert ver.status == "failed"
    assert ver.error is not None
    assert ver.error.code == "conversion_mismatch"
    assert ver.details["verification"]["removable"] is False


def test_2641_two_read_group_same_coordinate_swap_detected(tmp_path: Path) -> None:
    """Swapping two same-coordinate records from different read groups must be
    detected (requires samtools checksum -OO, not -O)."""
    root = tmp_path.resolve()
    bases = "ACGT" * 100
    m5 = hashlib.md5(bases.encode(), usedforsecurity=False).hexdigest()
    header = [
        "@HD\tVN:1.6\tSO:coordinate",
        f"@SQ\tSN:chr1\tLN:400\tM5:{m5}",
        "@RG\tID:g1\tSM:sample\tPL:ILLUMINA",
        "@RG\tID:g2\tSM:sample\tPL:ILLUMINA",
    ]
    r1 = "r1\t0\tchr1\t1\t60\t4M\t*\t0\t0\tACGT\tIIII\tRG:Z:g1"
    r2 = "r2\t0\tchr1\t1\t60\t4M\t*\t0\t0\tACGT\tHHHH\tRG:Z:g2"
    bam_a = _write_bam([*header, r1, r2], root / "two_rg_a.bam")
    bam_b = _write_bam([*header, r2, r1], root / "two_rg_b.bam")

    assert (
        bam_digest.decoded_bam_digest(bam_a, None)[0]
        != bam_digest.decoded_bam_digest(bam_b, None)[0]
    )
    with read_scope.limited_to_folders([root]):
        assert (
            bam_digest.stream_checksum_and_sha256(bam_a, None)[0]
            != bam_digest.stream_checksum_and_sha256(bam_b, None)[0]
        )


@pytest.mark.parametrize("mode", ["posix_real", "windows_ntfs", "windows_non_ntfs"])
def test_2641_unsampled_large_replacement_change_refuses_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """An in-place, same-length write outside the 3 MiB wgse-fp1 sample windows
    with restored mtime must stop source removal and leave the source in place."""
    root = tmp_path.resolve()
    src = root / "source.bam"
    src.write_bytes(b"source-alignment-payload")
    dst = root / "replacement.cram"
    # 4 MiB file: wgse-fp1 samples [0, 1 MiB), [1.5 MiB, 2.5 MiB), [3 MiB, 4 MiB),
    # leaving [1 MiB, 1.5 MiB) completely unsampled by wgse-fp1.
    size = FULL_FINGERPRINT_LIMIT + (1 << 20)
    unsampled_offset = (1 << 20) + 4096
    dst.write_bytes(b"\x55" * size)
    idx = root / "replacement.cram.crai"
    idx.write_bytes(b"index-payload")
    ref = root / "ref.fa"
    ref.write_text(">chr1\nACGT\n", encoding="ascii")

    # Sanity-check that our chosen byte offset is outside every wgse-fp1 window.
    windows = conversion_evidence.fingerprint_windows(size)
    assert not any(lo <= unsampled_offset < hi for lo, hi in windows)

    change_clock = {"val": 1_000_000}
    fixed_ctime = 42_000_000_000
    full_sha_calls: list[Path] = []
    real_identity = conversion_evidence.identity
    real_stat_values = conversion_evidence.stat_values

    if mode != "posix_real":
        monkeypatch.setattr(conversion_evidence.sys, "platform", "win32")
        monkeypatch.setattr(conversion_verification.sys, "platform", "win32")

        def frozen_ctime_stat(info: os.stat_result) -> conversion_evidence.FileStat:
            values = real_stat_values(info)
            values["ctime_ns"] = fixed_ctime
            return values

        monkeypatch.setattr(conversion_evidence, "stat_values", frozen_ctime_stat)

        if mode == "windows_ntfs":
            monkeypatch.setattr(
                conversion_evidence,
                "fd_change_time",
                lambda _fd: change_clock["val"],
            )
        else:
            monkeypatch.setattr(
                conversion_evidence,
                "fd_change_time",
                lambda _fd: None,
            )

    def spy_identity(path: Path) -> conversion_evidence.FileIdentity:
        full_sha_calls.append(Path(path))
        return real_identity(path)

    monkeypatch.setattr(conversion_evidence, "identity", spy_identity)

    with read_scope.limited_to_folders([root]):
        verified_src = real_identity(src)
        verified_dst = real_identity(dst)
        verified_idx = real_identity(idx)
        verified_ref = conversion_evidence.fast_identity(ref)
        if mode == "windows_ntfs":
            assert verified_dst.get("change_time") == 1_000_000
        elif mode == "windows_non_ntfs":
            assert "change_time" not in verified_dst

        # Modify one byte in-place in the unsampled gap and restore mtime.
        before_stat = dst.stat()
        with dst.open("r+b") as stream:
            stream.seek(unsampled_offset)
            stream.write(b"\xaa")
        os.utime(dst, ns=(before_stat.st_atime_ns, before_stat.st_mtime_ns))
        change_clock["val"] = 2_000_000

        # Confirm wgse-fp1 itself did NOT change (the edit is genuinely unsampled).
        assert fingerprint(dst) == verified_dst["fingerprint"]

        evidence = {
            "source": [verified_src],
            "outputs": [verified_dst],
            "index": verified_idx,
            "reference": str(ref),
            "ineligible": None,
            "reference_files": [verified_ref],
        }
        full_sha_calls.clear()
        with execution_context.bound(
            server_job=True,
            conversion_evidence=evidence,
        ):
            with pytest.raises(CodedError) as exc_info:
                conversion_verification.remove("ver-1", confirmed=True)
        assert exc_info.value.code == "conversion_changed"
        assert src.is_file()
        if mode == "windows_ntfs":
            # NTFS change_time catches the edit with zero full-file SHA-256 I/O.
            assert full_sha_calls == []
        elif mode == "windows_non_ntfs":
            # Without NTFS change_time on Windows, full SHA-256 fallback catches it.
            assert dst in full_sha_calls


def test_2641_samtools_without_checksum_subcommand_falls_back_to_python_decoder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When samtools < 1.22 lacks the checksum subcommand, verification falls back
    to the exact Python canonical decoder, succeeds on equivalent files, and
    catches mismatches."""
    root = tmp_path.resolve()
    real_samtools = get_tool_path("samtools")
    assert real_samtools is not None
    wrapper = _write_fake_tool(
        root,
        "samtools-1-21",
        (
            "import subprocess, sys\n"
            "args = sys.argv[1:]\n"
            "if args == ['checksum', '-h']:\n"
            "    sys.stderr.write(\"[main] unrecognized command 'checksum'\\n\")\n"
            "    sys.exit(1)\n"
            "if len(args) >= 3 and args[0] == 'view' and args[1] == '-u':\n"
            "    i = 2\n"
            "    valid = True\n"
            "    while i < len(args) and args[i] in ('-@', '-T', '--input-fmt-option'):\n"
            "        if i + 1 >= len(args) or not args[i + 1]:\n"
            "            valid = False\n"
            "            break\n"
            "        i += 2\n"
            "    rest = args[i:]\n"
            "    if valid and (rest == ['-'] or (len(rest) == 2 and rest[0] == '--' and bool(rest[1]))):\n"
            f"        res = subprocess.run([{real_samtools!r}, *args])\n"
            "        sys.exit(res.returncode)\n"
            "sys.stderr.write(f'unexpected samtools invocation: {args!r}\\n')\n"
            "sys.exit(2)\n"
        ),
        shell_body=(
            'if [ "$#" -eq 2 ] && [ "$1" = "checksum" ] && [ "$2" = "-h" ]; then\n'
            "  printf \"[main] unrecognized command 'checksum'\\n\" >&2\n"
            "  exit 1\n"
            "fi\n"
            "validate_view() {\n"
            '  [ "$#" -ge 3 ] && [ "$1" = "view" ] && [ "$2" = "-u" ] || return 1\n'
            "  shift 2\n"
            "  seen_target=0\n"
            '  while [ "$#" -gt 0 ]; do\n'
            '    case "$1" in\n'
            "      -@|-T|--input-fmt-option)\n"
            '        [ "$#" -ge 2 ] && [ -n "$2" ] || return 1\n'
            "        shift 2\n"
            "        ;;\n"
            "      --)\n"
            '        [ "$#" -eq 2 ] && [ -n "$2" ] || return 1\n'
            "        seen_target=1\n"
            "        return 0\n"
            "        ;;\n"
            "      -)\n"
            '        [ "$#" -eq 1 ] || return 1\n'
            "        seen_target=1\n"
            "        return 0\n"
            "        ;;\n"
            "      *)\n"
            "        return 1\n"
            "        ;;\n"
            "    esac\n"
            "  done\n"
            '  [ "$seen_target" -eq 1 ]\n'
            "}\n"
            'if validate_view "$@"; then\n'
            f'  exec {shlex.quote(real_samtools)} "$@"\n'
            "fi\n"
            "printf 'unexpected samtools invocation: %s\\n' \"$*\" >&2\n"
            "exit 2\n"
        ),
    )

    bam, ref = _make_alignment(
        root,
        [
            "r1\t1024\tchr1\t1\t60\t4M\t*\t0\t0\tACGT\tIIII\tRG:Z:g1\tMD:Z:4\tNM:i:0",
            "r2\t0\tchr1\t9\t40\t4M\t*\t0\t0\tACGT\tHHHH\tRG:Z:g1\tfx:f:0.50000006",
            "r3\t4\t*\t0\t0\t*\t*\t0\t0\tACGT\tHHHH\tRG:Z:g1",
        ],
        "legacy",
    )
    cram = root / "legacy.cram"
    _bam_to_cram(bam, ref, cram, write_index=True, version="3.0", store_tags=True)
    mismatch_bam, _ = _make_alignment(
        root,
        [
            "r1\t0\tchr1\t1\t60\t4M\t*\t0\t0\tACGT\tIIII\tRG:Z:g1\tMD:Z:4\tNM:i:0",
            "r2\t1024\tchr1\t9\t40\t4M\t*\t0\t0\tACGT\tHHHH\tRG:Z:g1\tfx:f:0.50000006",
            "r3\t4\t*\t0\t0\t*\t*\t0\t0\tACGT\tHHHH\tRG:Z:g1",
        ],
        "legacy_shifted",
    )

    monkeypatch.setattr(
        bam_digest,
        "get_tool_path",
        lambda name: wrapper if name == "samtools" else get_tool_path(name),
    )

    assert bam_digest.samtools_checksum_supported() is False
    bam_dig, bam_counts = bam_digest.decoded_bam_digest(bam, None, threads=2)
    cram_dig, cram_counts = bam_digest.decoded_bam_digest(
        cram, ref, stored_tags=True, threads=2
    )
    assert (bam_dig, bam_counts) == (cram_dig, cram_counts)
    assert dict(bam_counts) == {0: 1, 4: 1, 1024: 1}
    assert bam_digest.decoded_bam_digest(mismatch_bam, None)[0] != bam_dig

    with read_scope.limited_to_folders([root]):
        ok_evidence: conversion_evidence.ConversionEvidence = {
            "source": [conversion_evidence.fast_identity(bam)],
            "outputs": [conversion_evidence.fast_identity(cram)],
            "index": conversion_evidence.fast_identity(Path(f"{cram}.crai")),
            "reference": str(ref),
            "ineligible": None,
        }
        with execution_context.bound(
            server_job=True,
            compression_threads=2,
            conversion_evidence=ok_evidence,
        ):
            ver_ok = execute(
                VerifyConversionParams(conversion_job_id="legacy-ok"),
                lambda req: conversion_verification.verify(req.conversion_job_id),
                write_manifest=False,
            )
        assert ver_ok.status == "ok"
        assert ver_ok.details["verification"]["status"] == "equivalent"
        assert ver_ok.details["verification"]["removable"] is True
        assert ver_ok.details["verification"]["flag_counts"] == {
            "0": 1,
            "4": 1,
            "1024": 1,
        }
        assert (
            ver_ok.details["verification"]["source"][0]["sha256"]
            == hashlib.sha256(bam.read_bytes()).hexdigest()
        )

        bad_evidence: conversion_evidence.ConversionEvidence = {
            "source": [conversion_evidence.fast_identity(mismatch_bam)],
            "outputs": [conversion_evidence.fast_identity(cram)],
            "index": conversion_evidence.fast_identity(Path(f"{cram}.crai")),
            "reference": str(ref),
            "ineligible": None,
        }
        with execution_context.bound(
            server_job=True,
            compression_threads=2,
            conversion_evidence=bad_evidence,
        ):
            ver_bad = execute(
                VerifyConversionParams(conversion_job_id="legacy-bad"),
                lambda req: conversion_verification.verify(req.conversion_job_id),
                check=False,
                write_manifest=False,
            )
        assert ver_bad.status == "failed"
        assert ver_bad.error is not None
        assert ver_bad.error.code == "conversion_mismatch"
        assert ver_bad.details["verification"]["removable"] is False


def test_2641_validate_crai_order_rejects_descending_same_ref_containers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inline --write-index CRAI publication must reject descending same-reference
    container starts (matching HTSlib cram_index.c)."""
    root = tmp_path.resolve()

    def write_crai(name: str, text: str) -> Path:
        path = root / name
        with gzip.open(path, "wt", encoding="ascii") as stream:
            stream.write(text)
        return path

    # Valid CRAIs: ascending starts, reference switch, unmapped, empty.
    bam_module.validate_crai_order(
        write_crai(
            "valid.crai",
            "0\t100\t4\t467\t201\t88\n"
            "0\t200\t4\t775\t201\t87\n"
            "1\t50\t4\t1080\t201\t87\n"
            "-1\t0\t0\t1385\t181\t91\n",
        )
    )
    bam_module.validate_crai_order(write_crai("empty.crai", ""))

    # Invalid CRAI: same-reference container start 100 precedes previous start 200.
    bad_crai = write_crai(
        "descending.crai",
        "0\t200\t4\t467\t201\t88\n0\t100\t4\t775\t201\t87\n",
    )
    with pytest.raises(WGSExtractError, match="not sorted"):
        bam_module.validate_crai_order(bad_crai)

    # End-to-end: run_to_cram must abort publication when inline CRAI is unsorted.
    bases = "ACGT" * 250
    ref = _write_indexed_fasta(root / "ref.fa", "chr1", bases)
    unsorted_bam = _write_bam(
        [
            "@HD\tVN:1.6\tSO:unsorted",
            "@SQ\tSN:chr1\tLN:1000",
            "r1\t0\tchr1\t200\t60\t4M\t*\t0\t0\tACGT\tIIII",
            "r2\t0\tchr1\t100\t60\t4M\t*\t0\t0\tACGT\tIIII",
        ],
        root / "unsorted.bam",
        index=False,
    )

    real_run_command = bam_module.run_command

    def force_single_read_containers(cmd: list[Any], **kwargs: Any) -> Any:
        patched = list(cmd)
        if len(patched) >= 2 and patched[1] == "view" and "--write-index" in patched:
            idx = patched.index("--write-index") + 1
            patched[idx:idx] = [
                "--output-fmt-option",
                "seqs_per_slice=1",
                "--output-fmt-option",
                "slices_per_container=1",
            ]
        return real_run_command(patched, **kwargs)

    monkeypatch.setattr(bam_module, "run_command", force_single_read_containers)
    outdir = root / "out_unsorted"
    outdir.mkdir()
    res = api.reads.convert(
        api.ReadsConvertParams(to="cram", input=unsorted_bam, ref=ref, outdir=outdir),
        check=False,
    )
    assert res.status == "failed"
    assert res.error is not None
    assert "not sorted" in res.error.message
    assert not (outdir / "unsorted.cram").exists()
    assert not (outdir / "unsorted.cram.crai").exists()


@pytest.mark.parametrize("exit_code", [1, 0])
def test_2641_stream_checksum_aborts_immediately_on_broken_pipe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exit_code: int
) -> None:
    """Broken pipe during stream_checksum_and_sha256 must abort the file feed
    immediately, collect child stderr diagnostics, and fail closed."""
    root = tmp_path.resolve()
    payload_size = 12 << 20  # 12 MiB (3 stream chunks; much larger than OS pipe buffer)
    sample = root / "sample.bam"
    sample.write_bytes(b"X" * payload_size)

    expected_args = [
        "checksum",
        "-PCMc",
        "-OO",
        "-b",
        "0xfff",
        "-f",
        "0",
        "-F",
        "0",
        "-t",
        "*",
        "-T",
        "-v",
        "-",
    ]
    shell_validate = (
        'if [ "$#" -ne 14 ]'
        ' || [ "$1" != "checksum" ]'
        ' || [ "$2" != "-PCMc" ]'
        ' || [ "$3" != "-OO" ]'
        ' || [ "$4" != "-b" ]'
        ' || [ "$5" != "0xfff" ]'
        ' || [ "$6" != "-f" ]'
        ' || [ "$7" != "0" ]'
        ' || [ "$8" != "-F" ]'
        ' || [ "$9" != "0" ]'
        ' || [ "${10}" != "-t" ]'
        ' || [ "${11}" != "*" ]'
        ' || [ "${12}" != "-T" ]'
        ' || [ "${13}" != "-v" ]'
        ' || [ "${14}" != "-" ]; then\n'
        "  printf 'unexpected samtools invocation: %s\\n' \"$*\" >&2\n"
        "  exit 2\n"
        "fi\n"
    )
    if exit_code == 1:
        body = (
            "import sys\n"
            f"if sys.argv[1:] != {expected_args!r}:\n"
            "    sys.stderr.write(f'unexpected samtools invocation: {sys.argv[1:]!r}\\n')\n"
            "    sys.exit(2)\n"
            "sys.stdin.close()\n"
            "sys.stderr.write('synthetic checksum failure\\n')\n"
            "sys.stderr.flush()\n"
            "sys.exit(1)\n"
        )
        shell_body = (
            shell_validate
            + "exec 0<&-\n"
            + "printf 'synthetic checksum failure\\n' >&2\n"
            + "exit 1\n"
        )
    else:
        body = (
            "import sys\n"
            f"if sys.argv[1:] != {expected_args!r}:\n"
            "    sys.stderr.write(f'unexpected samtools invocation: {sys.argv[1:]!r}\\n')\n"
            "    sys.exit(2)\n"
            "sys.stdin.close()\n"
            "sys.stdout.write('all\\tall\\t0\\t1\\t1\\t1\\t1\\t1\\t1\\t1\\t1\\n')\n"
            "sys.stdout.flush()\n"
            "sys.exit(0)\n"
        )
        shell_body = (
            shell_validate
            + "exec 0<&-\n"
            + "printf 'all\\tall\\t0\\t1\\t1\\t1\\t1\\t1\\t1\\t1\\t1\\n'\n"
            + "exit 0\n"
        )
    fake_tool = _write_fake_tool(
        root, f"fake_samtools_{exit_code}", body, shell_body=shell_body
    )

    monkeypatch.setattr(bam_digest, "samtools_checksum_supported", lambda _t=None: True)
    monkeypatch.setattr(
        bam_digest,
        "get_tool_path",
        lambda name: fake_tool if name == "samtools" else get_tool_path(name),
    )

    bytes_read = 0
    real_fdopen = os.fdopen

    class _CountingReader:
        def __init__(self, inner: IO[bytes]) -> None:
            self._inner = inner

        def read(self, n: int = -1) -> bytes:
            nonlocal bytes_read
            data = self._inner.read(n)
            bytes_read += len(data)
            return data

        def fileno(self) -> int:
            return self._inner.fileno()

        def __enter__(self) -> _CountingReader:
            self._inner.__enter__()
            return self

        def __exit__(self, *args: object) -> None:
            self._inner.__exit__(*args)  # type: ignore[arg-type]

    monkeypatch.setattr(
        bam_digest.os,
        "fdopen",
        lambda fd, mode="r", *a, **kw: _CountingReader(real_fdopen(fd, mode, *a, **kw)),
    )

    with read_scope.limited_to_folders([root]):
        if exit_code == 1:
            with pytest.raises(subprocess.CalledProcessError) as exc_info:
                bam_digest.stream_checksum_and_sha256(sample, None)
            assert exc_info.value.returncode == 1
            assert b"synthetic checksum failure" in (exc_info.value.stderr or b"")
        else:
            with pytest.raises(ValueError, match="closed early"):
                bam_digest.stream_checksum_and_sha256(sample, None)

    assert bytes_read < payload_size // 2

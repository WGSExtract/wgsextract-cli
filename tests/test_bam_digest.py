"""Focused tests for native multi-threaded BAM/CRAM digest, single-pass conversion evidence, and threaded indexing (#2641)."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from tests.htslib_helpers import needs_htslib, sam_to_bam, write_fasta
from wgsextract_cli import api
from wgsextract_cli.api._runtime import execute
from wgsextract_cli.api._specs._server_bam import (
    RemoveSourceParams,
    VerifyConversionParams,
)
from wgsextract_cli.commands import bam as bam_module
from wgsextract_cli.core import (
    conversion_evidence,
    conversion_verification,
    execution_context,
    read_scope,
)
from wgsextract_cli.core.alignment import bam_digest
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.result_files import (
    FINGERPRINT_PREFIX,
    FULL_FINGERPRINT_LIMIT,
    fingerprint,
)
from wgsextract_cli.core.utils import run_command

pytestmark = needs_htslib


def _make_alignment(
    root: Path, records: list[str], name: str = "reads"
) -> tuple[Path, Path]:
    bases = "ACGT" * 100
    ref = root / "ref.fa"
    if not ref.exists():
        write_fasta(ref, {"chr1": bases})
    m5 = hashlib.md5(bases.encode(), usedforsecurity=False).hexdigest()
    bam = Path(
        sam_to_bam(
            [
                "@HD\tVN:1.6\tSO:coordinate",
                f"@SQ\tSN:chr1\tLN:400\tM5:{m5}",
                "@RG\tID:g1\tSM:sample\tPL:ILLUMINA",
                *records,
            ],
            root / f"{name}.bam",
        )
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
    run_command(
        [
            "samtools",
            "view",
            "-C",
            "--output-fmt-option",
            "version=3.0",
            "--output-fmt-option",
            "store_md=1",
            "--output-fmt-option",
            "store_nm=1",
            "-T",
            str(ref),
            "-o",
            str(cram),
            str(bam),
        ]
    )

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
    run_command(
        [
            "samtools",
            "view",
            "-C",
            "--output-fmt-option",
            "store_md=1",
            "--output-fmt-option",
            "store_nm=1",
            "-T",
            str(ref),
            "-o",
            str(no_md_cram),
            str(no_md_bam),
        ]
    )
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
    run_command(
        [
            "samtools",
            "view",
            "-C",
            "-T",
            str(ref),
            "-o",
            str(empty_cram),
            str(empty_bam),
        ]
    )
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
    payload = bytes((i * 37) & 0xFF for i in range(FULL_FINGERPRINT_LIMIT + 131_077))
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
            api.bam.to_cram(
                api.BamToCramParams(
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

        # 2. Eligible whole-file bam/to-cram uses fast_identity (never full-file SHA-256) and --write-index.
        with execution_context.bound(server_job=True, compression_threads=4):
            conv = api.bam.to_cram(
                api.BamToCramParams(input=bam, ref=ref, outdir=root / "cram", threads=4)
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

        # 5. bam/to-bam threads run_sam_index when sambamba is used (or writes index inline).
        index_calls.clear()
        with execution_context.bound(server_job=True, compression_threads=4):
            bam_res = api.bam.to_bam(
                api.BamToBamParams(input=cram, ref=ref, outdir=root / "back", threads=4)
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
    run_command(["samtools", "view", "-C", "-T", str(ref), "-o", str(cram), str(bam)])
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
        and cmd[cmd.index("-@") + 1] == "3"
        for cmd in commands
    )
    assert Path(f"{bam}.bai").is_file()
    assert Path(f"{cram}.crai").is_file()

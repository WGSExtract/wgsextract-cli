"""Tests for fast index verification (`reads index --verify` and `vcf index --verify`)."""

from __future__ import annotations

import errno
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from wgsextract_cli.api import reads, vcf
from wgsextract_cli.api._specs.reads import ReadsIndexParams
from wgsextract_cli.api.vcf_specs.files import VcfIndexParams
from wgsextract_cli.core.verify_index import (
    verify_alignment_index,
    verify_variant_index,
)


def _make_bam(
    folder: Path,
    name: str,
    contigs: tuple[tuple[str, int, tuple[int, ...]], ...],
    *,
    index: bool = True,
) -> tuple[Path, Path]:
    sam = folder / f"{name}.sam"
    lines = ["@HD\tVN:1.6\tSO:coordinate"]
    for contig, length, _ in contigs:
        lines.append(f"@SQ\tSN:{contig}\tLN:{length}")
    read_num = 0
    for contig, _, positions in contigs:
        for pos in positions:
            read_num += 1
            lines.append(
                f"r{read_num}\t0\t{contig}\t{pos}\t60\t20M\t*\t0\t0\t"
                + ("ACGT" * 5)
                + "\t"
                + ("I" * 20)
            )
    sam.write_text("\n".join(lines) + "\n", encoding="utf-8")
    bam = folder / f"{name}.bam"
    subprocess.run(["samtools", "view", "-b", "-o", str(bam), str(sam)], check=True)
    sam.unlink()
    bai = Path(f"{bam}.bai")
    if index:
        subprocess.run(["samtools", "index", str(bam)], check=True)
    return bam, bai


def _make_cram(
    folder: Path,
    name: str,
    contigs: tuple[tuple[str, int, tuple[int, ...]], ...],
    *,
    remove_ref: bool = False,
) -> tuple[Path, Path]:
    fa = folder / f"{name}_ref.fa"
    fa_lines = []
    for contig, length, _ in contigs:
        seq = ("ACGT" * ((length // 4) + 1))[:length]
        fa_lines.append(f">{contig}\n{seq}")
    fa.write_text("\n".join(fa_lines) + "\n", encoding="utf-8")
    subprocess.run(["samtools", "faidx", str(fa)], check=True)

    sam = folder / f"{name}.sam"
    lines = ["@HD\tVN:1.6\tSO:coordinate"]
    for contig, length, _ in contigs:
        lines.append(f"@SQ\tSN:{contig}\tLN:{length}")
    read_num = 0
    for contig, _, positions in contigs:
        for pos in positions:
            read_num += 1
            lines.append(
                f"r{read_num}\t0\t{contig}\t{pos}\t60\t20M\t*\t0\t0\t"
                + ("ACGT" * 5)
                + "\t"
                + ("I" * 20)
            )
    sam.write_text("\n".join(lines) + "\n", encoding="utf-8")
    cram = folder / f"{name}.cram"
    subprocess.run(
        ["samtools", "view", "-C", "-T", str(fa), "-o", str(cram), str(sam)],
        check=True,
    )
    subprocess.run(["samtools", "index", str(cram)], check=True)
    sam.unlink()
    if remove_ref:
        fa.unlink()
        Path(f"{fa}.fai").unlink()
    return cram, Path(f"{cram}.crai")


def _make_vcf(
    folder: Path,
    name: str,
    records: tuple[tuple[str, int, str, str], ...],
    contigs: tuple[tuple[str, int], ...],
    *,
    bcf: bool = False,
    index: bool = True,
) -> tuple[Path, Path]:
    plain = folder / f"{name}.vcf"
    lines = ["##fileformat=VCFv4.2"]
    for contig, length in contigs:
        lines.append(f"##contig=<ID={contig},length={length}>")
    lines.append("#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO")
    for chrom, pos, ref, alt in records:
        lines.append(f"{chrom}\t{pos}\t.\t{ref}\t{alt}\t50\tPASS\t.")
    plain.write_text("\n".join(lines) + "\n", encoding="utf-8")

    if bcf:
        out = folder / f"{name}.bcf"
        subprocess.run(
            ["bcftools", "view", "-Ob", "-o", str(out), str(plain)], check=True
        )
        idx = Path(f"{out}.csi")
        if index:
            subprocess.run(["bcftools", "index", "-c", str(out)], check=True)
    else:
        out = folder / f"{name}.vcf.gz"
        with out.open("wb") as handle:
            subprocess.run(["bgzip", "-c", str(plain)], stdout=handle, check=True)
        idx = Path(f"{out}.tbi")
        if index:
            subprocess.run(["bcftools", "index", "-t", str(out)], check=True)
    plain.unlink()
    return out, idx


def _make_stale(main_file: Path, index_file: Path, delta_sec: int = 3600) -> int:
    main_mtime = main_file.stat().st_mtime
    older = main_mtime - delta_sec
    os.utime(index_file, (older, older))
    stale_ns = index_file.stat().st_mtime_ns
    assert stale_ns < main_file.stat().st_mtime_ns
    return stale_ns


def test_bam_verify_stale_valid_refreshes_mtime(tmp_path: Path) -> None:
    bam, bai = _make_bam(
        tmp_path,
        "sample",
        (
            ("chr1", 1000, (10, 200, 800)),
            ("chr2", 1000, (50, 500)),
            ("chr3", 1000, (100, 900)),
            ("chr4", 1000, (25, 750)),
        ),
    )
    _make_stale(bam, bai)

    res = reads.index(ReadsIndexParams(input=bam, verify=True))

    assert res.status == "ok"
    assert res.metrics["index_valid"] is True
    assert res.metrics["contigs_sampled"] == 3
    assert res.metrics["timestamp_refreshed"] is True
    assert res.metrics["index_path"] == str(bai)
    assert bai.stat().st_mtime_ns >= bam.stat().st_mtime_ns


def test_bam_verify_no_touch_leaves_mtime_unchanged(tmp_path: Path) -> None:
    bam, bai = _make_bam(tmp_path, "sample", (("chr1", 1000, (10, 50)),))
    stale_ns = _make_stale(bam, bai)

    res = reads.index(ReadsIndexParams(input=bam, verify=True, touch=False))

    assert res.status == "ok"
    assert res.metrics["index_valid"] is True
    assert res.metrics["timestamp_refreshed"] is False
    assert bai.stat().st_mtime_ns == stale_ns


def test_cram_verify_stale_valid_without_reference(tmp_path: Path) -> None:
    cram, crai = _make_cram(
        tmp_path,
        "sample",
        (
            ("chr1", 1000, (10, 300)),
            ("chr2", 1000, (100, 600)),
            ("chr3", 1000, (50, 800)),
            ("chr4", 1000, (20, 900)),
        ),
        remove_ref=True,
    )
    _make_stale(cram, crai)

    res = reads.index(ReadsIndexParams(input=cram, verify=True))

    assert res.status == "ok"
    assert res.metrics["index_valid"] is True
    assert res.metrics["contigs_sampled"] == 3
    assert res.metrics["timestamp_refreshed"] is True
    assert crai.stat().st_mtime_ns >= cram.stat().st_mtime_ns


def test_vcf_and_bcf_verify_stale_valid_refreshes_mtime(tmp_path: Path) -> None:
    contigs = (("chr1", 1000), ("chr2", 1000), ("chr3", 1000), ("chr4", 1000))
    records = (
        ("chr1", 10, "A", "G"),
        ("chr1", 500, "C", "T"),
        ("chr2", 100, "G", "A"),
        ("chr3", 250, "T", "C"),
        ("chr4", 800, "A", "T"),
    )
    vcfgz, tbi = _make_vcf(tmp_path, "sample", records, contigs, bcf=False)
    _make_stale(vcfgz, tbi)

    res = vcf.index(VcfIndexParams(vcf_input=vcfgz, verify=True))
    assert res.status == "ok"
    assert res.metrics["index_valid"] is True
    assert res.metrics["contigs_sampled"] == 3
    assert res.metrics["timestamp_refreshed"] is True
    assert tbi.stat().st_mtime_ns >= vcfgz.stat().st_mtime_ns

    bcf_file, csi = _make_vcf(tmp_path, "sample_bcf", records, contigs, bcf=True)
    _make_stale(bcf_file, csi)

    bcf_res = vcf.index(VcfIndexParams(vcf_input=bcf_file, verify=True))
    assert bcf_res.status == "ok"
    assert bcf_res.metrics["index_valid"] is True
    assert bcf_res.metrics["contigs_sampled"] == 3
    assert bcf_res.metrics["timestamp_refreshed"] is True
    assert csi.stat().st_mtime_ns >= bcf_file.stat().st_mtime_ns


def test_corrupt_and_mismatched_indexes_fail_without_touching_mtime(
    tmp_path: Path,
) -> None:
    # 1. Truncated BAI
    bam, bai = _make_bam(tmp_path, "trunc_bam", (("chr1", 1000, (10, 50)),))
    bai.write_bytes(bai.read_bytes()[:8])
    stale_bai_ns = _make_stale(bam, bai)

    res = reads.index(ReadsIndexParams(input=bam, verify=True), check=False)
    assert res.status == "failed"
    assert res.metrics["index_valid"] is False
    assert res.metrics["timestamp_refreshed"] is False
    assert bai.stat().st_mtime_ns == stale_bai_ns

    # 2. Swapped BAM index from a different file
    bam_a, bai_a = _make_bam(
        tmp_path, "bam_a", (("chr1", 1000, (10, 20)), ("chr2", 1000, (50,)))
    )
    bam_b, bai_b = _make_bam(
        tmp_path,
        "bam_b",
        (
            ("chr1", 1000, tuple(range(10, 900, 15))),
            ("chr2", 1000, tuple(range(20, 800, 15))),
            ("chr3", 1000, (100, 200)),
        ),
    )
    shutil.copyfile(bai_b, bai_a)
    stale_swapped_bam_ns = _make_stale(bam_a, bai_a)

    res_swap_bam = reads.index(ReadsIndexParams(input=bam_a, verify=True), check=False)
    assert res_swap_bam.status == "failed"
    assert res_swap_bam.metrics["index_valid"] is False
    assert bai_a.stat().st_mtime_ns == stale_swapped_bam_ns

    # 3. Swapped CRAM index from a different CRAM
    cram_a, crai_a = _make_cram(
        tmp_path, "cram_a", (("chr1", 1000, (10,)), ("chr2", 1000, (100,)))
    )
    cram_b, crai_b = _make_cram(
        tmp_path,
        "cram_b",
        (("chr1", 1000, (50, 200, 400)), ("chr2", 1000, (300, 500, 700))),
    )
    shutil.copyfile(crai_b, crai_a)
    stale_crai_ns = _make_stale(cram_a, crai_a)

    res_swap_cram = verify_alignment_index(cram_a, touch=True)
    assert res_swap_cram.valid is False
    assert res_swap_cram.timestamp_refreshed is False
    assert crai_a.stat().st_mtime_ns == stale_crai_ns

    # 4. Truncated TBI
    contigs = (("chr1", 1000), ("chr2", 1000))
    vcf_t, tbi_t = _make_vcf(tmp_path, "trunc_vcf", (("chr1", 10, "A", "G"),), contigs)
    tbi_t.write_bytes(tbi_t.read_bytes()[:12])
    stale_tbi_ns = _make_stale(vcf_t, tbi_t)

    res_tbi = vcf.index(VcfIndexParams(vcf_input=vcf_t, verify=True), check=False)
    assert res_tbi.status == "failed"
    assert res_tbi.metrics["index_valid"] is False
    assert tbi_t.stat().st_mtime_ns == stale_tbi_ns

    # 5. Swapped TBI from a different VCF
    vcf_a, tbi_a = _make_vcf(
        tmp_path, "vcf_a", (("chr1", 10, "A", "G"),), (("chr1", 1000),)
    )
    vcf_b, tbi_b = _make_vcf(
        tmp_path,
        "vcf_b",
        (("chr1", 50, "C", "T"), ("chr2", 200, "G", "A")),
        (("chr1", 1000), ("chr2", 1000)),
    )
    shutil.copyfile(tbi_b, tbi_a)
    stale_swap_tbi_ns = _make_stale(vcf_a, tbi_a)

    res_swap_vcf = verify_variant_index(vcf_a, compression="bgzf", touch=True)
    assert res_swap_vcf.valid is False
    assert res_swap_vcf.timestamp_refreshed is False
    assert tbi_a.stat().st_mtime_ns == stale_swap_tbi_ns


def test_missing_index_reports_invalid_cleanly(tmp_path: Path) -> None:
    bam, _ = _make_bam(tmp_path, "no_idx", (("chr1", 1000, (10,)),), index=False)
    res_bam = reads.index(ReadsIndexParams(input=bam, verify=True), check=False)
    assert res_bam.status == "failed"
    assert res_bam.metrics["index_valid"] is False
    assert "missing" in str(res_bam.metrics.get("reason", "")).lower()

    vcfgz, _ = _make_vcf(
        tmp_path,
        "no_idx",
        (("chr1", 10, "A", "G"),),
        (("chr1", 1000),),
        index=False,
    )
    res_vcf = vcf.index(VcfIndexParams(vcf_input=vcfgz, verify=True), check=False)
    assert res_vcf.status == "failed"
    assert res_vcf.metrics["index_valid"] is False
    assert "missing" in str(res_vcf.metrics.get("reason", "")).lower()


def test_readonly_permission_error_on_utime_handled_gracefully(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bam, bai = _make_bam(tmp_path, "ro_bam", (("chr1", 1000, (10, 100)),))
    stale_ns = _make_stale(bam, bai)

    def _deny_utime(*_args: object, **_kwargs: object) -> None:
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(os, "utime", _deny_utime)

    res = reads.index(ReadsIndexParams(input=bam, verify=True))

    assert res.status == "ok"
    assert res.metrics["index_valid"] is True
    assert res.metrics["timestamp_refreshed"] is False
    assert "read-only" in str(res.metrics.get("reason", "")).lower()
    assert bai.stat().st_mtime_ns == stale_ns


def test_cli_and_preflight_verify_index(tmp_path: Path) -> None:
    from wgsextract_cli.main import main
    from wgsextract_cli.server.path_guard import PathGuard
    from wgsextract_cli.server.preflight_resources import plan_resources
    from wgsextract_cli.server.transport import Estimate

    bam, bai = _make_bam(tmp_path, "cli_sample", (("chr1", 1000, (10, 200)),))
    _make_stale(bam, bai)

    # Server resource preflight for verify=True should use 0 output bytes and verify step.
    guard = PathGuard([tmp_path])
    estimate: Estimate = {
        "ready": True,
        "params": {"input": str(bam), "verify": True},
        "working_copy_mode": "off",
        "diagnostics": [],
        "steps": [],
        "output_bytes": None,
        "temp_bytes": None,
        "memory_bytes": None,
        "download_bytes": None,
        "disk": [],
        "threads": None,
        "wall_time_class": None,
        "unknown": [],
        "uncertainty": [],
    }
    plan_resources(
        estimate,
        "reads/index",
        {"input": [bam]},
        ReadsIndexParams(input=bam, verify=True),
        {"input": str(bam), "verify": True},
        str(tmp_path),
        guard,
    )
    assert estimate["output_bytes"] == 0
    assert estimate["steps"] == ["Verify alignment index"]
    assert estimate["threads"] == 1

    # CLI invocation refreshes stale BAM index timestamp and exits cleanly.
    main(["reads", "index", "--input", str(bam), "--verify"])
    assert bai.stat().st_mtime_ns >= bam.stat().st_mtime_ns

    # CLI invocation for VCF --verify --no-touch succeeds without changing mtime.
    vcfgz, tbi = _make_vcf(
        tmp_path, "cli_vcf", (("chr1", 10, "A", "G"),), (("chr1", 1000),)
    )
    stale_tbi_ns = _make_stale(vcfgz, tbi)
    main(["vcf", "index", "--vcf-input", str(vcfgz), "--verify", "--no-touch"])
    assert tbi.stat().st_mtime_ns == stale_tbi_ns

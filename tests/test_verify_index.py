"""Tests for fast index verification (`reads index --verify` and `vcf index --verify`)."""

from __future__ import annotations

import errno
import gzip
import os
import shutil
import struct
import subprocess
import sys
import time
import zlib
from pathlib import Path

import pytest

from wgsextract_cli.api import reads, vcf
from wgsextract_cli.api._specs.reads import ReadsIndexParams
from wgsextract_cli.api.vcf_specs.files import VcfIndexParams
from wgsextract_cli.commands.vcf import index_files
from wgsextract_cli.core import verify_index as verify_index_mod
from wgsextract_cli.core.utils import UsageError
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


def _assert_refreshed_if_supported(
    refreshed: object, main_file: Path, index_file: Path
) -> None:
    if os.utime in os.supports_fd:
        assert refreshed is True
        assert index_file.stat().st_mtime_ns >= main_file.stat().st_mtime_ns
    else:
        assert refreshed is False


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
    assert res.metrics["index_path"] == str(bai)
    _assert_refreshed_if_supported(res.metrics["timestamp_refreshed"], bam, bai)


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
    _assert_refreshed_if_supported(res.metrics["timestamp_refreshed"], cram, crai)


@pytest.mark.parametrize("during_publish", [False, True])
def test_vcf_index_discards_offsets_if_source_changes(
    tmp_path, monkeypatch, during_publish
):
    contigs = (("chr1", 1000),)
    source, index = _make_vcf(
        tmp_path, "sample", (("chr1", 10, "A", "G"),), contigs, index=False
    )
    other, _ = _make_vcf(
        tmp_path, "other", (("chr1", 500, "G", "A"),), contigs, index=False
    )
    if during_publish:
        replace = os.replace

        def swap_on_publish(src, dst):
            replace(src, dst)
            if Path(dst) == index:
                replace(other, source)

        monkeypatch.setattr(os, "replace", swap_on_publish)
    else:
        run = index_files.run_command

        def swap_after_index(cmd, **options):
            done = run(cmd, **options)
            if cmd[:2] == ["bcftools", "index"]:
                other.replace(source)
            return done

        monkeypatch.setattr(index_files, "run_command", swap_after_index)
    result = vcf.index(VcfIndexParams(vcf_input=source), check=False)
    assert not index.exists()
    assert result.error is not None and "changed while indexing" in result.error.message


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
    _assert_refreshed_if_supported(res.metrics["timestamp_refreshed"], vcfgz, tbi)

    bcf_file, csi = _make_vcf(tmp_path, "sample_bcf", records, contigs, bcf=True)
    _make_stale(bcf_file, csi)

    bcf_res = vcf.index(VcfIndexParams(vcf_input=bcf_file, verify=True))
    assert bcf_res.status == "ok"
    assert bcf_res.metrics["index_valid"] is True
    assert bcf_res.metrics["contigs_sampled"] == 3
    _assert_refreshed_if_supported(
        bcf_res.metrics["timestamp_refreshed"], bcf_file, csi
    )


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
    monkeypatch.setattr(os, "supports_fd", os.supports_fd | {_deny_utime})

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

    # CLI invocation refreshes stale BAM index timestamp when supported and exits cleanly.
    main(["reads", "index", "--input", str(bam), "--verify"])
    if os.utime in os.supports_fd:
        assert bai.stat().st_mtime_ns >= bam.stat().st_mtime_ns

    # CLI invocation for VCF --verify --no-touch succeeds without changing mtime.
    vcfgz, tbi = _make_vcf(
        tmp_path, "cli_vcf", (("chr1", 10, "A", "G"),), (("chr1", 1000),)
    )
    stale_tbi_ns = _make_stale(vcfgz, tbi)
    main(["vcf", "index", "--vcf-input", str(vcfgz), "--verify", "--no-touch"])
    assert tbi.stat().st_mtime_ns == stale_tbi_ns


def test_header_only_bai_with_identical_contigs_rejected(tmp_path: Path) -> None:
    """Finding #1: a header-only BAM's BAI with identical @SQ contigs must be rejected."""
    contigs_populated = (
        ("chr1", 1000, (10, 200)),
        ("chr2", 1000, (50, 300)),
        ("chr3", 1000, (100,)),
    )
    contigs_empty = (
        ("chr1", 1000, ()),
        ("chr2", 1000, ()),
        ("chr3", 1000, ()),
    )
    pop_bam, pop_bai = _make_bam(tmp_path, "populated", contigs_populated)
    _empty_bam, empty_bai = _make_bam(tmp_path, "header_only", contigs_empty)
    shutil.copyfile(empty_bai, pop_bai)
    stale_ns = _make_stale(pop_bam, pop_bai)

    outcome = verify_alignment_index(pop_bam, touch=True)
    assert outcome.valid is False
    assert outcome.timestamp_refreshed is False
    assert pop_bai.stat().st_mtime_ns == stale_ns


def test_damage_confined_to_unsampled_contig_linear_offset_rejected(
    tmp_path: Path,
) -> None:
    """Finding #1: damage in an unsampled contig's BAI linear offset must be caught."""
    # 5 contigs -> sampled contigs are indices 0, 2, 4; contig index 1 (chr2) is unsampled.
    bam, bai = _make_bam(
        tmp_path,
        "five_contigs",
        (
            ("chr1", 1000, (10,)),
            ("chr2", 1000, (20,)),
            ("chr3", 1000, (30,)),
            ("chr4", 1000, (40,)),
            ("chr5", 1000, (50,)),
        ),
    )
    raw = bytearray(bai.read_bytes())
    # Walk BAI binary layout to contig index 1 (chr2) and corrupt its linear offset (ioffset).
    pos = 4  # skip BAI\x01
    (n_ref,) = struct.unpack_from("<i", raw, pos)
    pos += 4
    assert n_ref == 5
    corrupted = False
    for ref_idx in range(n_ref):
        (n_bin,) = struct.unpack_from("<i", raw, pos)
        pos += 4
        for _ in range(n_bin):
            pos += 4  # bin_id
            (n_chunk,) = struct.unpack_from("<i", raw, pos)
            pos += 4 + n_chunk * 16
        (n_intv,) = struct.unpack_from("<i", raw, pos)
        pos += 4
        if ref_idx == 1 and n_intv > 0:
            # Point the linear offset at byte 1 (not a BGZF block header!).
            struct.pack_into("<Q", raw, pos, 1 << 16)
            corrupted = True
            break
        pos += n_intv * 8
    assert corrupted
    bai.write_bytes(bytes(raw))
    stale_ns = _make_stale(bam, bai)

    outcome = verify_alignment_index(bam, touch=True)
    assert outcome.valid is False
    assert outcome.timestamp_refreshed is False
    assert bai.stat().st_mtime_ns == stale_ns


def test_index_probe_limit_returns_inconclusive_without_touching(
    tmp_path: Path,
) -> None:
    """Finding #1: exceeding max_index_bytes must return inconclusive, never valid."""
    bam, bai = _make_bam(tmp_path, "oversize", (("chr1", 1000, (10, 200)),))
    stale_ns = _make_stale(bam, bai)

    outcome = verify_alignment_index(bam, touch=True, max_index_bytes=16)
    assert outcome.inconclusive is True
    assert outcome.valid is None
    assert outcome.timestamp_refreshed is False
    assert bai.stat().st_mtime_ns == stale_ns

    vcfgz, tbi = _make_vcf(
        tmp_path, "oversize_vcf", (("chr1", 10, "A", "G"),), (("chr1", 1000),)
    )
    stale_tbi_ns = _make_stale(vcfgz, tbi)
    vcf_outcome = verify_variant_index(
        vcfgz, compression="bgzf", touch=True, max_index_bytes=16
    )
    assert vcf_outcome.inconclusive is True
    assert vcf_outcome.valid is None
    assert vcf_outcome.timestamp_refreshed is False
    assert tbi.stat().st_mtime_ns == stale_tbi_ns


def test_cram_empty_gzip_crai_and_deleted_row_rejected(tmp_path: Path) -> None:
    """Finding #2: empty gzip CRAI and CRAI with a deleted mapped row must be rejected."""
    cram, crai = _make_cram(
        tmp_path,
        "multi",
        (
            ("chr1", 1000, (10, 200)),
            ("chr2", 1000, (50, 400)),
            ("chr3", 1000, (100, 600)),
        ),
        remove_ref=True,
    )
    original_lines = gzip.decompress(crai.read_bytes()).decode("ascii").splitlines()
    assert len(original_lines) >= 2

    # 1. Empty gzip CRAI on populated CRAM
    crai.write_bytes(gzip.compress(b""))
    stale_empty_ns = _make_stale(cram, crai)
    res_empty = verify_alignment_index(cram, touch=True)
    assert res_empty.valid is False
    assert res_empty.timestamp_refreshed is False
    assert crai.stat().st_mtime_ns == stale_empty_ns

    # 2. CRAI with one complete mapped row deleted
    partial = "\n".join(original_lines[:-1]) + "\n"
    crai.write_bytes(gzip.compress(partial.encode("ascii")))
    stale_partial_ns = _make_stale(cram, crai)
    res_partial = verify_alignment_index(cram, touch=True)
    assert res_partial.valid is False
    assert res_partial.timestamp_refreshed is False
    assert crai.stat().st_mtime_ns == stale_partial_ns


def test_cram_streaming_crai_budgets_return_inconclusive(tmp_path: Path) -> None:
    """Finding #7: bounded streaming CRAI parser returns inconclusive on byte/row exhaustion."""
    cram, crai = _make_cram(
        tmp_path,
        "budget",
        (("chr1", 1000, (10,)), ("chr2", 1000, (50,))),
        remove_ref=True,
    )
    stale_ns = _make_stale(cram, crai)

    res_rows = verify_alignment_index(cram, touch=True, max_crai_rows=1)
    assert res_rows.inconclusive is True
    assert res_rows.valid is None
    assert res_rows.timestamp_refreshed is False
    assert crai.stat().st_mtime_ns == stale_ns

    res_bytes = verify_alignment_index(cram, touch=True, max_crai_bytes=8)
    assert res_bytes.inconclusive is True
    assert res_bytes.valid is None
    assert res_bytes.timestamp_refreshed is False
    assert crai.stat().st_mtime_ns == stale_ns


def test_symlink_and_hardlink_sidecar_refused_and_preflight_keeps_guard(
    tmp_path: Path,
) -> None:
    """Finding #3: reject symlinked/hard-linked indexes and keep index_access_problem when touch=True."""
    from wgsextract_cli.server.operation_specs import get_operation_spec
    from wgsextract_cli.server.path_guard import PathGuard
    from wgsextract_cli.server.preflight_readiness import check_inputs

    # 1. Symlinked BAI refused
    bam_s, bai_s = _make_bam(tmp_path, "sym_bam", (("chr1", 1000, (10,)),))
    real_bai = tmp_path / "external_real.bai"
    shutil.move(str(bai_s), str(real_bai))
    bai_s.symlink_to(real_bai)
    res_sym = verify_alignment_index(bam_s, touch=True)
    assert res_sym.valid is False
    assert res_sym.timestamp_refreshed is False

    # 2. Hard-linked BAI refused
    bam_h, bai_h = _make_bam(tmp_path, "hard_bam", (("chr1", 1000, (10,)),))
    hard_alias = tmp_path / "hard_alias.bai"
    os.link(bai_h, hard_alias)
    stale_h_ns = _make_stale(bam_h, bai_h)
    res_hard = verify_alignment_index(bam_h, touch=True)
    assert res_hard.valid is False
    assert res_hard.timestamp_refreshed is False
    assert bai_h.stat().st_mtime_ns == stale_h_ns

    # 3. Preflight keeps index_access_problem active when touch=True (default verify)
    guard = PathGuard([tmp_path])
    op = get_operation_spec("reads/index")
    assert op is not None
    readiness = check_inputs(
        "reads/index",
        ReadsIndexParams(input=bam_h, verify=True, touch=True),
        {"input": str(bam_h), "verify": True, "touch": True},
        {"input": [bam_h]},
        guard,
        set(),
    )
    assert any(
        d["code"] == "index_destination_unavailable" for d in readiness.diagnostics
    )


def test_readonly_verify_no_touch_submission_on_readonly_dir(tmp_path: Path) -> None:
    """Finding #4: --verify --no-touch succeeds on a read-only input directory without adding it to write_folders."""
    from wgsextract_cli.server.job_paths import prepare_submission, write_folders
    from wgsextract_cli.server.operation_specs import get_operation_spec
    from wgsextract_cli.server.path_guard import PathGuard

    ro_dir = tmp_path / "ro_mount"
    ro_dir.mkdir()
    out_dir = tmp_path / "out_dir"
    out_dir.mkdir()
    bam, bai = _make_bam(ro_dir, "ro_sample", (("chr1", 1000, (10,)),))
    vcfgz, tbi = _make_vcf(
        ro_dir, "ro_variants", (("chr1", 10, "A", "G"),), (("chr1", 1000),)
    )
    _make_stale(bam, bai)
    _make_stale(vcfgz, tbi)

    ro_dir.chmod(0o555)
    try:
        # Exact-file read-only grant including sidecars (no parent directory write access).
        allowed_files = [bam, bai, vcfgz, tbi]
        guard = PathGuard([out_dir], files=allowed_files)
        for op_name, payload in (
            ("reads/index", {"input": str(bam), "verify": True, "touch": False}),
            ("vcf/index", {"vcf_input": str(vcfgz), "verify": True, "touch": False}),
        ):
            op = get_operation_spec(op_name)
            assert op is not None
            sub = prepare_submission(
                op,
                payload,
                guard,
                allowed=[str(out_dir)],
                allowed_files=[str(p) for p in allowed_files],
                network="off",
                allow_large_download=False,
                rerun=False,
                default_outdir=None,
            )
            assert sub.diagnostic is None
            folders = write_folders(op, sub.values, None)
            assert os.path.normcase(str(ro_dir)) not in folders

        # Actually execute read-only --verify --no-touch under production worker read_scope
        # and chmod 0o555 without parent directory write access.
        from wgsextract_cli.core import read_scope

        with read_scope.limited_to_folders([out_dir], files=allowed_files):
            bam_res = reads.index(ReadsIndexParams(input=bam, verify=True, touch=False))
            assert bam_res.status == "ok"
            assert bam_res.metrics["index_valid"] is True
            assert bam_res.metrics["timestamp_refreshed"] is False

            vcf_res = vcf.index(
                VcfIndexParams(vcf_input=vcfgz, verify=True, touch=False)
            )
            assert vcf_res.status == "ok"
            assert vcf_res.metrics["index_valid"] is True
            assert vcf_res.metrics["timestamp_refreshed"] is False
    finally:
        ro_dir.chmod(0o755)


def test_no_touch_without_verify_rejected_before_any_write(tmp_path: Path) -> None:
    """Finding #5 & #11: --no-touch without --verify raises UsageError in API and CLI before touching index."""
    from wgsextract_cli.main import main

    bam, bai = _make_bam(tmp_path, "guard_bam", (("chr1", 1000, (10,)),))
    orig_bam_bytes = bai.read_bytes()
    orig_bam_mtime = _make_stale(bam, bai)

    with pytest.raises(UsageError, match="--no-touch"):
        ReadsIndexParams(input=bam, verify=False, touch=False)
    with pytest.raises(SystemExit) as exc_bam:
        main(["reads", "index", "--input", str(bam), "--no-touch"])
    assert exc_bam.value.code != 0
    assert bai.read_bytes() == orig_bam_bytes
    assert bai.stat().st_mtime_ns == orig_bam_mtime

    vcfgz, tbi = _make_vcf(
        tmp_path, "guard_vcf", (("chr1", 10, "A", "G"),), (("chr1", 1000),)
    )
    orig_tbi_bytes = tbi.read_bytes()
    orig_tbi_mtime = _make_stale(vcfgz, tbi)

    with pytest.raises(UsageError, match="--no-touch"):
        VcfIndexParams(vcf_input=vcfgz, verify=False, touch=False)
    with pytest.raises(SystemExit) as exc_vcf:
        main(["vcf", "index", "--vcf-input", str(vcfgz), "--no-touch"])
    assert exc_vcf.value.code != 0
    assert tbi.read_bytes() == orig_tbi_bytes
    assert tbi.stat().st_mtime_ns == orig_tbi_mtime


def test_probe_deadline_and_early_reject_clean_up_process_registry() -> None:
    """Finding #6: stalled child times out cleanly and early-rejected record reaps & unregisters."""
    from wgsextract_cli.core.process_registry import proc_registry

    before_count = sum(len(procs) for procs in proc_registry.processes.values())

    # 1. Stalled child exceeds monotonic deadline
    start = time.monotonic()
    ok, err, recs, timed_out = verify_index_mod._probe_records(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        contig_col=0,
        pos_col=1,
        expected_contig="chr1",
        timeout_sec=0.35,
    )
    elapsed = time.monotonic() - start
    assert ok is False
    assert timed_out is True
    assert recs == []
    assert err and "timed out" in err.lower()
    assert elapsed < 5.0
    assert sum(len(procs) for procs in proc_registry.processes.values()) == before_count

    # 2. Wrong contig on first line triggers early exit and still reaps + unregisters child
    ok2, err2, _recs2, timed_out2 = verify_index_mod._probe_records(
        [
            sys.executable,
            "-c",
            "import sys, time; print('chrWRONG\\t10', flush=True); time.sleep(30)",
        ],
        contig_col=0,
        pos_col=1,
        expected_contig="chr1",
        timeout_sec=5.0,
    )
    assert ok2 is False
    assert timed_out2 is False
    assert err2 and "chrWRONG" in err2
    assert sum(len(procs) for procs in proc_registry.processes.values()) == before_count


def test_hash_prefixed_sam_read_name_not_dropped(tmp_path: Path) -> None:
    """Finding #10: valid SAM records whose QNAME starts with '#' must not be stripped."""
    sam = tmp_path / "hash_qname.sam"
    sam.write_text(
        "@HD\tVN:1.6\tSO:coordinate\n"
        "@SQ\tSN:chr1\tLN:1000\n"
        "#read_1\t0\tchr1\t42\t60\t20M\t*\t0\t0\t"
        + ("ACGT" * 5)
        + "\t"
        + ("I" * 20)
        + "\n",
        encoding="utf-8",
    )
    bam = tmp_path / "hash_qname.bam"
    subprocess.run(["samtools", "view", "-b", "-o", str(bam), str(sam)], check=True)
    subprocess.run(["samtools", "index", str(bam)], check=True)
    bai = Path(f"{bam}.bai")
    _make_stale(bam, bai)

    outcome = verify_alignment_index(bam, touch=True)
    assert outcome.valid is True
    assert outcome.contigs_sampled == 1
    _assert_refreshed_if_supported(outcome.timestamp_refreshed, bam, bai)


def test_clamped_mtime_reports_timestamp_refreshed_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding #11: if filesystem clamps/ignores mtime below main file, report timestamp_refreshed=False."""
    bam, bai = _make_bam(tmp_path, "clamped", (("chr1", 1000, (10, 100)),))
    stale_ns = _make_stale(bam, bai)

    # Simulate a filesystem where os.utime succeeds silently without advancing mtime.
    def _noop_utime(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(os, "utime", _noop_utime)
    monkeypatch.setattr(os, "supports_fd", os.supports_fd | {_noop_utime})

    outcome = verify_alignment_index(bam, touch=True)
    assert outcome.valid is True
    assert outcome.timestamp_refreshed is False
    assert outcome.reason and "filesystem" in outcome.reason.lower()
    assert bai.stat().st_mtime_ns == stale_ns


def test_bgzf_offset_budget_exhaustion_returns_inconclusive(tmp_path: Path) -> None:
    """Round 2 #1: exceeding max_bgzf_offsets returns inconclusive, never silently samples."""
    bam, bai = _make_bam(
        tmp_path,
        "multi_block",
        (("chr1", 1000, (10, 200)), ("chr2", 1000, (50, 400))),
    )
    stale_ns = _make_stale(bam, bai)

    outcome = verify_alignment_index(bam, touch=True, max_bgzf_offsets=1)
    assert outcome.inconclusive is True
    assert outcome.valid is None
    assert outcome.timestamp_refreshed is False
    assert bai.stat().st_mtime_ns == stale_ns


def test_binary_index_bin_id_chunk_order_and_isize_validation(tmp_path: Path) -> None:
    """Round 2 #2: reject out-of-range bin IDs, reversed chunks, and low-16-bit offsets > ISIZE."""
    bam, bai = _make_bam(tmp_path, "bin_check", (("chr1", 1000, (10, 50)),))
    orig = bai.read_bytes()

    # Locate the first data bin (non-pseudo) in BAI for ref 0.
    pos = 8  # BAI\x01 + n_ref
    (n_bin,) = struct.unpack_from("<i", orig, pos)
    pos += 4
    data_bin_pos: int | None = None
    for _ in range(n_bin):
        (bid,) = struct.unpack_from("<I", orig, pos)
        (n_chunk,) = struct.unpack_from("<i", orig, pos + 4)
        if bid != 37450 and n_chunk > 0 and data_bin_pos is None:
            data_bin_pos = pos
            break
        pos += 8 + n_chunk * 16
    assert data_bin_pos is not None

    # 1. Invalid bin ID (37449 is invalid in BAI/TBI)
    bad_bin = bytearray(orig)
    struct.pack_into("<I", bad_bin, data_bin_pos, 37449)
    bai.write_bytes(bytes(bad_bin))
    stale_1 = _make_stale(bam, bai)
    res_1 = verify_alignment_index(bam, touch=True)
    assert res_1.valid is False
    assert bai.stat().st_mtime_ns == stale_1

    # 2. Reversed chunk range (chunk_beg >= chunk_end)
    bad_chunk = bytearray(orig)
    c_beg, c_end = struct.unpack_from("<2Q", orig, data_bin_pos + 8)
    struct.pack_into("<2Q", bad_chunk, data_bin_pos + 8, c_end, c_beg)
    bai.write_bytes(bytes(bad_chunk))
    stale_2 = _make_stale(bam, bai)
    res_2 = verify_alignment_index(bam, touch=True)
    assert res_2.valid is False
    assert bai.stat().st_mtime_ns == stale_2

    # 3. Low 16-bit uncompressed offset exceeding the BGZF block's ISIZE
    bad_isize = bytearray(orig)
    bad_beg = ((c_beg >> 16) << 16) | 0xFFFE
    bad_end = max(c_end, bad_beg + 1)
    struct.pack_into("<2Q", bad_isize, data_bin_pos + 8, bad_beg, bad_end)
    bai.write_bytes(bytes(bad_isize))
    stale_3 = _make_stale(bam, bai)
    res_3 = verify_alignment_index(bam, touch=True)
    assert res_3.valid is False
    assert bai.stat().st_mtime_ns == stale_3


def test_cram_same_container_middle_slice_deletion_rejected(tmp_path: Path) -> None:
    """Round 2 #3: deleting a middle slice row inside a multi-slice CRAM container is rejected."""
    fa = tmp_path / "ref.fa"
    fa.write_text(">chr1\n" + ("ACGT" * 5000) + "\n", encoding="utf-8")
    subprocess.run(["samtools", "faidx", str(fa)], check=True)
    sam = tmp_path / "multi_slice.sam"
    lines = ["@HD\tVN:1.6\tSO:coordinate", "@SQ\tSN:chr1\tLN:20000"]
    for i in range(6):
        lines.append(
            f"r{i}\t0\tchr1\t{10 + i * 200}\t60\t20M\t*\t0\t0\t"
            + ("ACGT" * 5)
            + "\t"
            + ("I" * 20)
        )
    sam.write_text("\n".join(lines) + "\n", encoding="utf-8")
    cram = tmp_path / "multi_slice.cram"
    subprocess.run(
        [
            "samtools",
            "view",
            "-C",
            "-T",
            str(fa),
            "--output-fmt-option",
            "seqs_per_slice=2",
            "--output-fmt-option",
            "slices_per_container=3",
            "-o",
            str(cram),
            str(sam),
        ],
        check=True,
    )
    subprocess.run(["samtools", "index", str(cram)], check=True)
    crai = Path(f"{cram}.crai")
    fa.unlink()
    Path(f"{fa}.fai").unlink()

    crai_lines = gzip.decompress(crai.read_bytes()).decode("ascii").splitlines()
    assert len(crai_lines) == 3
    # Confirm all 3 slices share the exact same container offset.
    container_offsets = {line.split("\t")[3] for line in crai_lines}
    assert len(container_offsets) == 1

    # Valid intact 3-slice container passes first.
    _make_stale(cram, crai)
    ok_res = verify_alignment_index(cram, touch=True)
    assert ok_res.valid is True
    _assert_refreshed_if_supported(ok_res.timestamp_refreshed, cram, crai)

    # Delete the middle slice row -> must be rejected without touching mtime!
    deleted_mid = "\n".join([crai_lines[0], crai_lines[2]]) + "\n"
    crai.write_bytes(gzip.compress(deleted_mid.encode("ascii")))
    stale_ns = _make_stale(cram, crai)
    bad_res = verify_alignment_index(cram, touch=True)
    assert bad_res.valid is False
    assert bad_res.timestamp_refreshed is False
    assert crai.stat().st_mtime_ns == stale_ns


def test_no_pathname_utime_fallback_when_fd_utime_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 2 #4: never fall back to pathname os.utime when os.supports_fd lacks os.utime."""
    bam, bai = _make_bam(tmp_path, "no_fd_utime", (("chr1", 1000, (10,)),))
    stale_ns = _make_stale(bam, bai)
    monkeypatch.setattr(os, "supports_fd", set())

    outcome = verify_alignment_index(bam, touch=True)
    assert outcome.valid is True
    assert outcome.timestamp_refreshed is False
    assert outcome.reason and "file-descriptor" in outcome.reason.lower()
    assert bai.stat().st_mtime_ns == stale_ns


def test_ambiguous_competing_sidecars_return_inconclusive(tmp_path: Path) -> None:
    """Round 2 #5: refuse refresh when competing companion indexes (.bai + .csi) coexist."""
    bam, bai = _make_bam(tmp_path, "dual_idx", (("chr1", 1000, (10, 50)),))
    subprocess.run(["samtools", "index", "-c", str(bam)], check=True)
    csi = Path(f"{bam}.csi")
    assert bai.is_file() and csi.is_file()
    stale_bai = _make_stale(bam, bai)
    stale_csi = _make_stale(bam, csi)

    outcome = verify_alignment_index(bam, touch=True)
    assert outcome.inconclusive is True
    assert outcome.valid is None
    assert outcome.timestamp_refreshed is False
    assert bai.stat().st_mtime_ns == stale_bai
    assert csi.stat().st_mtime_ns == stale_csi


def test_placed_unmapped_and_unplaced_bam_reads_verified_against_idxstats(
    tmp_path: Path,
) -> None:
    """Round 2 #6: retain SAM FLAG (0x4) to verify placed-unmapped and unplaced (*) records."""
    sam = tmp_path / "unmapped_mix.sam"
    sam.write_text(
        "@HD\tVN:1.6\tSO:coordinate\n"
        "@SQ\tSN:chr1\tLN:1000\n"
        "u1\t4\tchr1\t10\t0\t*\t*\t0\t0\tACGTACGTAC\tIIIIIIIIII\n"
        "m1\t0\tchr1\t50\t60\t10M\t*\t0\t0\tACGTACGTAC\tIIIIIIIIII\n"
        "u2\t4\t*\t0\t0\t*\t*\t0\t0\tACGTACGTAC\tIIIIIIIIII\n",
        encoding="utf-8",
    )
    bam = tmp_path / "unmapped_mix.bam"
    subprocess.run(["samtools", "view", "-b", "-o", str(bam), str(sam)], check=True)
    subprocess.run(["samtools", "index", str(bam)], check=True)
    bai = Path(f"{bam}.bai")
    _make_stale(bam, bai)

    ok_res = verify_alignment_index(bam, touch=True)
    assert ok_res.valid is True
    _assert_refreshed_if_supported(ok_res.timestamp_refreshed, bam, bai)

    # Swap in a header-only BAI -> placed-unmapped read u1 must trigger rejection!
    _empty, empty_bai = _make_bam(tmp_path, "empty_for_unmapped", (("chr1", 1000, ()),))
    shutil.copyfile(empty_bai, bai)
    stale_ns = _make_stale(bam, bai)
    bad_res = verify_alignment_index(bam, touch=True)
    assert bad_res.valid is False
    assert bai.stat().st_mtime_ns == stale_ns


def test_ctime_change_detected_between_verify_and_refresh(tmp_path: Path) -> None:
    """Round 2 #8: st_ctime_ns change (same size & mtime) invalidates identity check before utime."""
    bam, bai = _make_bam(tmp_path, "ctime_check", (("chr1", 1000, (10,)),))
    stale_ns = _make_stale(bam, bai)

    with verify_index_mod._pinned_pair(bam, bai) as (
        main_fd,
        main_id,
        index_fd,
        index_id,
        err,
    ):
        assert err is None and main_fd is not None and main_id is not None
        assert index_fd is not None and index_id is not None
        assert verify_index_mod._identities_unchanged(
            bam, main_fd, main_id, bai, index_fd, index_id
        )
        # In-place metadata change updates st_ctime_ns on POSIX while keeping
        # size & mtime_ns identical. On Windows, st_ctime_ns is file creation
        # time rather than inode change time, so os.chmod does not alter it;
        # simulate a changed ctime_ns directly on the pinned identity there.
        check_main_id = main_id
        if os.name == "nt":
            check_main_id = verify_index_mod._FileIdentity(
                dev=main_id.dev,
                ino=main_id.ino,
                size=main_id.size,
                mtime_ns=main_id.mtime_ns,
                ctime_ns=main_id.ctime_ns - 1,
                atime_ns=main_id.atime_ns,
                lstat_id=(
                    verify_index_mod._FileIdentity(
                        dev=main_id.lstat_id.dev,
                        ino=main_id.lstat_id.ino,
                        size=main_id.lstat_id.size,
                        mtime_ns=main_id.lstat_id.mtime_ns,
                        ctime_ns=main_id.lstat_id.ctime_ns - 1,
                        atime_ns=main_id.lstat_id.atime_ns,
                    )
                    if main_id.lstat_id is not None
                    else None
                ),
            )
        else:
            os.chmod(bam, 0o600)
            assert bam.stat().st_size == main_id.size
            assert bam.stat().st_mtime_ns == main_id.mtime_ns
        refreshed, changed, _note = verify_index_mod._refresh_index_mtime(
            bam, main_fd, check_main_id, bai, index_fd, index_id, kind="bam", touch=True
        )
        assert changed is True
        assert refreshed is False
        assert bai.stat().st_mtime_ns == stale_ns


def test_descendant_holding_stdout_after_launcher_exit_is_killed_cleanly() -> None:
    """Round 2 #9: terminate process group even when launcher exited while grandchild holds stdout."""
    from wgsextract_cli.core.process_registry import proc_registry

    before_count = sum(len(procs) for procs in proc_registry.processes.values())
    script = (
        "import subprocess, sys; "
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
        "sys.exit(0)"
    )
    start = time.monotonic()
    ok, err, _recs, timed_out = verify_index_mod._probe_records(
        [sys.executable, "-c", script],
        contig_col=0,
        pos_col=1,
        expected_contig="chr1",
        timeout_sec=0.5,
    )
    elapsed = time.monotonic() - start
    assert ok is False
    assert timed_out is True
    assert err and "timed out" in err.lower()
    assert elapsed < 5.0
    assert sum(len(procs) for procs in proc_registry.processes.values()) == before_count


def test_consecutive_out_of_order_chunks_and_extra_metadata_chunk_rejected(
    tmp_path: Path,
) -> None:
    """Round 3 #1: reject overlapping/out-of-order consecutive chunks and non-2-chunk metadata bins."""
    bam, bai = _make_bam(tmp_path, "chunk_order", (("chr1", 1000, (10, 50)),))
    orig = bai.read_bytes()

    # Locate ref 0 bins in BAI: BAI\x01 + n_ref(4) + n_bin(4)
    pos = 8
    (n_bin,) = struct.unpack_from("<i", orig, pos)
    pos += 4
    bin_spans: list[tuple[int, int, int, int]] = []  # (bid, start, end, n_chunk)
    cur = pos
    for _ in range(n_bin):
        (bid,) = struct.unpack_from("<I", orig, cur)
        (n_chunk,) = struct.unpack_from("<i", orig, cur + 4)
        bin_end = cur + 8 + n_chunk * 16
        bin_spans.append((bid, cur, bin_end, n_chunk))
        cur = bin_end
    linear_tail = orig[cur:]

    # 1. Data bin with 2 consecutive overlapping/out-of-order chunks (prev_end > next_beg)
    data_bin = next(item for item in bin_spans if item[0] != 37450 and item[3] >= 1)
    bid, bstart, bend, _ = data_bin
    c_beg, c_end = struct.unpack_from("<2Q", orig, bstart + 8)
    rebuilt_data = (
        orig[:bstart]
        + struct.pack("<Ii", bid, 2)
        + struct.pack("<4Q", c_beg, c_end, c_beg, c_end)
        + orig[bend:]
    )
    bai.write_bytes(rebuilt_data)
    stale_1 = _make_stale(bam, bai)
    res_1 = verify_alignment_index(bam, touch=True)
    assert res_1.valid is False
    assert res_1.timestamp_refreshed is False
    assert bai.stat().st_mtime_ns == stale_1

    # 2. Metadata pseudo-bin (37450) with an extra 3rd chunk pair (n_chunk == 3)
    meta_bin = next(item for item in bin_spans if item[0] == 37450)
    mbid, mstart, mend, mn = meta_bin
    assert mn == 2
    rebuilt_meta = (
        orig[:mstart]
        + struct.pack("<Ii", mbid, 3)
        + orig[mstart + 8 : mend]
        + struct.pack("<2Q", 0, 0)
        + orig[mend:]
    )
    assert rebuilt_meta.endswith(linear_tail)
    bai.write_bytes(rebuilt_meta)
    stale_2 = _make_stale(bam, bai)
    res_2 = verify_alignment_index(bam, touch=True)
    assert res_2.valid is False
    assert res_2.timestamp_refreshed is False
    assert bai.stat().st_mtime_ns == stale_2


def test_competing_companion_appearing_mid_verification_blocks_refresh(
    tmp_path: Path,
) -> None:
    """Round 3 #2: re-enumerating sidecars before utime refuses refresh if a competing index appeared."""
    bam, bai = _make_bam(tmp_path, "mid_race", (("chr1", 1000, (10,)),))
    stale_ns = _make_stale(bam, bai)

    with verify_index_mod._pinned_pair(bam, bai) as (
        main_fd,
        main_id,
        index_fd,
        index_id,
        err,
    ):
        assert err is None and main_fd is not None and main_id is not None
        assert index_fd is not None and index_id is not None
        # A competing .csi appears while verification is in progress.
        Path(f"{bam}.csi").write_bytes(b"competing")
        refreshed, changed, note = verify_index_mod._refresh_index_mtime(
            bam, main_fd, main_id, bai, index_fd, index_id, kind="bam", touch=True
        )
        assert changed is True
        assert refreshed is False
        assert note and "sidecars" in note.lower()
        assert bai.stat().st_mtime_ns == stale_ns


def test_cram_header_budget_cap_and_eof_distinction(tmp_path: Path) -> None:
    """Round 3 #3 & Round 4 #1: cap CRAM header reads by max_header_bytes and distinguish budget vs EOF."""
    cram, _crai = _make_cram(
        tmp_path, "hdr_budget", (("chr1", 1000, (10, 200)),), remove_ref=True
    )
    cram_size = cram.stat().st_size
    fd = os.open(cram, os.O_RDONLY)
    try:
        # 1. max_header_bytes < 10 on a valid full-sized CRAM -> inconclusive (budget), NOT invalid!
        status_tiny, _, _ = verify_index_mod._walk_cram_containers(
            fd, cram_size, max_header_bytes=8
        )
        assert status_tiny == "inconclusive"

        # 2. Budget just large enough for actual header succeeds.
        status_ok, containers, _ = verify_index_mod._walk_cram_containers(
            fd, cram_size, max_header_bytes=64
        )
        assert status_ok == "ok" and containers and len(containers) >= 1
    finally:
        os.close(fd)

    # 3. Physically truncated CRAM with only 8 bytes after 26-byte file definition -> invalid (EOF)!
    trunc = tmp_path / "trunc.cram"
    trunc.write_bytes(cram.read_bytes()[:34])
    tfd = os.open(trunc, os.O_RDONLY)
    try:
        status_eof, _, _ = verify_index_mod._walk_cram_containers(
            tfd, trunc.stat().st_size, max_header_bytes=4096
        )
        assert status_eof == "invalid"
    finally:
        os.close(tfd)

    # 4. Equal-budget / physical EOF truncated right inside the CRAM v3 header CRC -> invalid (not inconclusive)!
    # Build a synthetic CRAM v3 container with 20 1-byte landmarks whose file ends 2 bytes into the 4-byte CRC.
    # Remaining container bytes == 37 == max_header_bytes (worst-case needed = 15 + 20*5 + 4 = 119 > 37).
    cram_def = cram.read_bytes()[:26]
    header_prefix = (
        struct.pack("<i", 100)  # container payload length
        + bytes(
            [0, 1, 10, 1, 0, 10, 1, 20]
        )  # ref=0,start=1,span=10,nrec=1,cnt=0,bases=10,nblk=1,n_lm=20
        + bytes(range(1, 21))  # 20 valid 1-byte ITF8 landmarks
        + b"\x00\x00"  # truncated 2 bytes of 4-byte CRC32
    )
    trunc_crc = tmp_path / "trunc_crc.cram"
    trunc_crc.write_bytes(cram_def + header_prefix)
    cfd = os.open(trunc_crc, os.O_RDONLY)
    try:
        status_crc, _, _ = verify_index_mod._walk_cram_containers(
            cfd,
            trunc_crc.stat().st_size,
            max_header_bytes=len(header_prefix),
        )
        assert status_crc == "invalid"
    finally:
        os.close(cfd)

    # 5. Multi-landmark CRAM container (> 64-byte header) with max_header_bytes=80 exercises the
    # second bounded pread (64 -> 80) and succeeds without reading past max_header_bytes!
    fa = tmp_path / "many_slices_ref.fa"
    fa.write_text(">chr1\n" + ("ACGT" * 20000) + "\n", encoding="utf-8")
    subprocess.run(["samtools", "faidx", str(fa)], check=True)
    sam = tmp_path / "many_slices.sam"
    sam_lines = ["@HD\tVN:1.6\tSO:coordinate", "@SQ\tSN:chr1\tLN:80000"]
    for i in range(24):
        sam_lines.append(
            f"r{i}\t0\tchr1\t{10 + i * 1000}\t60\t20M\t*\t0\t0\t"
            + ("ACGT" * 5)
            + "\t"
            + ("I" * 20)
        )
    sam.write_text("\n".join(sam_lines) + "\n", encoding="utf-8")
    many_cram = tmp_path / "many_slices.cram"
    subprocess.run(
        [
            "samtools",
            "view",
            "-C",
            "-T",
            str(fa),
            "--output-fmt-option",
            "seqs_per_slice=1",
            "--output-fmt-option",
            "slices_per_container=24",
            "-o",
            str(many_cram),
            str(sam),
        ],
        check=True,
    )
    mfd = os.open(many_cram, os.O_RDONLY)
    try:
        # 24 slices -> header is >64 bytes (~68-74 bytes):
        # max_header_bytes=64 hits the budget (-> inconclusive); max_header_bytes=80 triggers
        # the second bounded pread (64 -> 80) and succeeds!
        status_tight, _, _ = verify_index_mod._walk_cram_containers(
            mfd, many_cram.stat().st_size, max_header_bytes=64
        )
        assert status_tight == "inconclusive"

        status_second, many_containers, _ = verify_index_mod._walk_cram_containers(
            mfd, many_cram.stat().st_size, max_header_bytes=80
        )
        assert status_second == "ok" and many_containers and len(many_containers) >= 1
        assert any(len(c.landmarks) == 24 for c in many_containers.values())
    finally:
        os.close(mfd)


def _bgzf_block(payload: bytes) -> bytes:
    comp = zlib.compressobj(level=1, method=zlib.DEFLATED, wbits=-15)
    body = comp.compress(payload) + comp.flush()
    bsize = 18 + len(body) + 8 - 1
    header = struct.pack(
        "<4sIBBHBBHH",
        b"\x1f\x8b\x08\x04",
        0,
        0,
        255,
        6,
        66,
        67,
        2,
        bsize,
    )
    trailer = struct.pack("<II", zlib.crc32(payload) & 0xFFFFFFFF, len(payload))
    return header + body + trailer


def test_2764_multi_thousand_bgzf_offsets_validate_under_default_budget(
    tmp_path: Path,
) -> None:
    """Indexes with > 4,096 distinct BGZF offsets validate under the default budget,
    while an explicit low max_bgzf_offsets still returns inconclusive=True."""
    block_count = 5_000
    vcfgz = tmp_path / "many_blocks.vcf.gz"
    header = (
        "##fileformat=VCFv4.2\n"
        f"##contig=<ID=chr1,length={(block_count + 2) * 16384}>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
    ).encode("ascii")
    chunks = [_bgzf_block(header)]
    for i in range(block_count):
        pos = i * 16384 + 1
        chunks.append(
            _bgzf_block(f"chr1\t{pos}\t.\tA\tG\t50\tPASS\t.\n".encode("ascii"))
        )
    chunks.append(_bgzf_block(b""))  # BGZF EOF marker
    vcfgz.write_bytes(b"".join(chunks))

    subprocess.run(["bcftools", "index", "-t", str(vcfgz)], check=True)
    tbi = Path(f"{vcfgz}.tbi")
    stale_ns = _make_stale(vcfgz, tbi)

    # Explicit low budget still triggers inconclusive=True without touching mtime.
    capped = verify_variant_index(
        vcfgz, compression="bgzf", touch=True, max_bgzf_offsets=4096
    )
    assert capped.inconclusive is True
    assert capped.valid is None
    assert capped.timestamp_refreshed is False
    assert tbi.stat().st_mtime_ns == stale_ns

    # Default budget (500,000) validates all 5,000+ distinct BGZF offsets cleanly.
    outcome = verify_variant_index(vcfgz, compression="bgzf", touch=True)
    assert outcome.valid is True
    assert outcome.inconclusive is False
    _assert_refreshed_if_supported(outcome.timestamp_refreshed, vcfgz, tbi)


def test_windows_crt_fstat_zero_dev_ino_matches_lstat_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows CRT os.fstat returns st_dev=0, st_ino=0 while lstat returns NTFS IDs."""
    from wgsextract_cli.core import verify_index

    bam = tmp_path / "sample.bam"
    index = tmp_path / "sample.bam.bai"
    bam.write_bytes(b"bam-bytes")
    index.write_bytes(b"bai-bytes")

    real_fstat = os.fstat

    def _win_crt_fstat(fd: int) -> os.stat_result:
        st = real_fstat(fd)
        return os.stat_result(
            (
                st.st_mode,
                0,  # st_ino == 0 on Windows CRT fstat
                0,  # st_dev == 0 on Windows CRT fstat
                st.st_nlink,
                st.st_uid,
                st.st_gid,
                st.st_size,
                int(st.st_atime),
                int(st.st_mtime),
                int(st.st_ctime),
            )
        )

    monkeypatch.setattr(os, "fstat", _win_crt_fstat)
    with verify_index._pinned_pair(bam, index) as (
        main_fd,
        main_id,
        index_fd,
        index_id,
        err,
    ):
        assert err is None
        assert main_fd is not None and main_id is not None
        assert index_fd is not None and index_id is not None
        assert main_id.dev == 0 and main_id.ino == 0
        assert verify_index._identities_unchanged(
            bam, main_fd, main_id, index, index_fd, index_id
        )
        # Replacing or changing the directory entry still gets caught via lstat.
        if os.name == "nt":
            assert index_id.lstat_id is not None
            swapped = verify_index._FileIdentity(
                dev=index_id.lstat_id.dev,
                ino=index_id.lstat_id.ino + 1,
                size=index_id.lstat_id.size,
                mtime_ns=index_id.lstat_id.mtime_ns,
                ctime_ns=index_id.lstat_id.ctime_ns,
                atime_ns=index_id.lstat_id.atime_ns,
            )
            assert not index_id.same_path_version(swapped)
        else:
            replacement = tmp_path / "replacement.bam.bai"
            replacement.write_bytes(b"bai-bytes")
            replacement.replace(index)
            assert not verify_index._identities_unchanged(
                bam, main_fd, main_id, index, index_fd, index_id
            )

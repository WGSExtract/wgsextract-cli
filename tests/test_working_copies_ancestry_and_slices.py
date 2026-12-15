"""Tests for two-tier SSD staging on ancestry/admixture, targeted slices, and ZFS detection."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import pytest

from tests.ancestry_helpers import build, reads_bam
from tests.disk_volumes import GIB, Volumes, fake_mountinfo
from tests.htslib_helpers import needs_htslib, needs_tools
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli import api
from wgsextract_cli.commands.ancestry import admixture
from wgsextract_cli.commands.health.common import Alignment
from wgsextract_cli.commands.qc import contamination as qc_contamination
from wgsextract_cli.core import ancestry_reference, working_copies
from wgsextract_cli.core import drive_speed as drives
from wgsextract_cli.core import utils as core_utils
from wgsextract_cli.core.utils import run_command

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

TRUTH = [0.6, 0.3, 0.1, 0.0, 0.0, 0.0, 0.0]


@pytest.fixture
def disks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    archive, ssd = tmp_path / "archive", tmp_path / "ssd"
    archive.mkdir()
    ssd.mkdir()
    volumes = Volumes(monkeypatch)
    fake_mountinfo(monkeypatch)
    volumes.free.update({archive: 100, ssd: 100})
    speeds = {archive: "slow", ssd: "fast"}

    def speed(path: Path) -> str:
        resolved = path.resolve()
        return next(
            (kind for base, kind in speeds.items() if resolved.is_relative_to(base)),
            "unknown",
        )

    monkeypatch.setattr(working_copies, "drive_speed", speed)
    return archive, ssd, volumes, speeds


def _write_multi_contig_cram(folder: Path) -> tuple[Path, Path, dict[str, int]]:
    """Create a small indexed multi-contig CRAM (chr1, chr2, chrY) with reads on each."""
    lengths = {"chr1": 50_000, "chr2": 50_000, "chrY": 2_000}
    ref = folder / "ref.fa"
    ref.write_text(
        "".join(
            f">{name}\n{'ACGT' * (length // 4)}\n" for name, length in lengths.items()
        ),
        encoding="utf-8",
        newline="\n",
    )
    run_command(["samtools", "faidx", str(ref)])
    sam = folder / "reads.sam"
    seq = "ACGT" * 25
    qual = "I" * len(seq)
    lines = [
        "@HD\tVN:1.6\tSO:coordinate",
        *(f"@SQ\tSN:{name}\tLN:{length}" for name, length in lengths.items()),
        "@RG\tID:rg1\tSM:SAMPLE1",
        f"r_chr1_1\t0\tchr1\t1000\t60\t{len(seq)}M\t*\t0\t0\t{seq}\t{qual}\tRG:Z:rg1",
        f"r_chr2_1\t0\tchr2\t2000\t60\t{len(seq)}M\t*\t0\t0\t{seq}\t{qual}\tRG:Z:rg1",
        f"r_chry_1\t0\tchrY\t500\t60\t{len(seq)}M\t*\t0\t0\t{seq}\t{qual}\tRG:Z:rg1",
        f"r_chry_2\t0\tchrY\t1200\t60\t{len(seq)}M\t*\t0\t0\t{seq}\t{qual}\tRG:Z:rg1",
    ]
    sam.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    cram = folder / "sample.cram"
    run_command(["samtools", "view", "-C", "-T", str(ref), "-o", str(cram), str(sam)])
    run_command(["samtools", "index", str(cram)])
    sam.unlink()
    return cram, ref, lengths


# --- ZFS drive_speed classification ------------------------------------------


def test_zfs_hdd_pool_is_classified_slow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    zpool_status = (
        b"  pool: nas\n"
        b" state: ONLINE\n"
        b"config:\n"
        b"\n"
        b"\tNAME           STATE     READ WRITE CKSUM\n"
        b"\tnas            ONLINE       0     0     0\n"
        b"\t  raidz1-0     ONLINE       0     0     0\n"
        b"\t    /dev/sdb1  ONLINE       0     0     0\n"
        b"\t    /dev/sdc1  ONLINE       0     0     0\n"
        b"\n"
        b"errors: No known data errors\n"
    )

    def fake_cmd(*argv: str) -> bytes:
        if argv[0] == "findmnt":
            return b"nas/data zfs\n"
        if Path(argv[0]).name == "zpool":
            return zpool_status
        if argv[0] == "lsblk":
            return b"part 1 0 \ndisk 1 0 usb\n"
        return b""

    monkeypatch.setattr(drives, "command_bytes", fake_cmd)
    assert drives.drive_speed(tmp_path) == "slow"


def test_zfs_ssd_pool_ignores_hdd_spare_and_aux_sections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    zpool_status = (
        b"  pool: fastpool\n"
        b" state: ONLINE\n"
        b"config:\n"
        b"\n"
        b"\tNAME              STATE     READ WRITE CKSUM\n"
        b"\tfastpool          ONLINE       0     0     0\n"
        b"\t  mirror-0        ONLINE       0     0     0\n"
        b"\t    /dev/nvme0n1p1 ONLINE      0     0     0\n"
        b"\t    /dev/nvme1n1p1 ONLINE      0     0     0\n"
        b"\tspares\n"
        b"\t  /dev/sda1       AVAIL\n"
        b"\n"
        b"errors: No known data errors\n"
    )
    inspected: list[str] = []

    def fake_cmd(*argv: str) -> bytes:
        if argv[0] == "findmnt":
            return b"fastpool/data zfs\n"
        if Path(argv[0]).name == "zpool":
            return zpool_status
        if argv[0] == "lsblk":
            disk = argv[-1]
            inspected.append(disk)
            if "nvme" in disk:
                return b"part 0 0 nvme\ndisk 0 0 nvme\n"
            return b"part 1 0 sata\ndisk 1 0 sata\n"
        return b""

    monkeypatch.setattr(drives, "command_bytes", fake_cmd)
    assert drives.drive_speed(tmp_path) == "fast"
    assert inspected == ["/dev/nvme0n1p1", "/dev/nvme1n1p1"]


def test_zpool_binary_falls_back_to_sbin_when_not_on_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    real_is_file = Path.is_file
    monkeypatch.setattr(
        Path,
        "is_file",
        lambda self: str(self) == "/usr/sbin/zpool" or real_is_file(self),
    )
    assert drives._zpool_binary() == "/usr/sbin/zpool"


# --- Region & scope helpers ---------------------------------------------------


def test_min_max_regions_and_scope_fraction() -> None:
    lengths = {"chr1": 100_000, "chrY": 10_000, "HLA-A:01": 5_000}
    spans = working_copies.min_max_regions(
        [("chrY", 1_500), ("chrY", 9_800), ("chrY", 2_000)],
        padding=500,
        lengths=lengths,
    )
    assert spans == ["chrY:1000-10000"]

    frac = working_copies.regions_scope_fraction(
        ["chrY:1000-5000", "chrY:4000-10000", "HLA-A:01:1-1000"],
        lengths,
    )
    assert frac is not None
    # chrY covers 9001 bp (999..10000), HLA-A:01 covers 1000 bp -> 10001 / 115000.
    assert frac == pytest.approx(10_001 / 115_000, rel=1e-6)


# --- 3-tier working_alignment_slice -------------------------------------------


@needs_tools("samtools")
def test_working_alignment_slice_extracts_bounded_cram_slice_and_cleans_up(
    disks,
) -> None:
    archive, ssd, *_ = disks
    cram, ref, lengths = _write_multi_contig_cram(archive)
    regions = working_copies.min_max_regions(
        [("chrY", 500), ("chrY", 1200)], padding=200, lengths=lengths
    )
    with working_copies.working_copy_options(working_copy_dir=ssd):
        with ExitStack() as held:
            staged = Path(
                working_copies.working_alignment_slice(
                    held,
                    str(cram),
                    regions,
                    reference=str(ref),
                    access="sampled",
                    lengths=lengths,
                    indexed=True,
                )
            )
            assert staged != cram
            assert staged.is_relative_to(ssd)
            assert staged.suffix == ".bam"
            assert staged.with_suffix(".bam.bai").is_file()
            # Disposable slice only — did not populate the persistent full cache.
            assert list(working_copies.working_copy_caches()) == []
            # Slice holds only the 2 chrY reads, not chr1 or chr2.
            count = run_command(
                ["samtools", "view", "-c", str(staged)], capture_output=True
            ).stdout.strip()
            assert count == "2"
            slice_dir = staged.parent
            assert slice_dir.is_dir()
        # ExitStack cleanup removes the temporary SSD slice completely.
        assert not staged.exists()
        assert not slice_dir.exists()
        assert list(ssd.iterdir()) == []


@needs_tools("samtools")
def test_working_alignment_slice_reuses_existing_full_ssd_copy(
    disks, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive, ssd, *_ = disks
    cram, ref, lengths = _write_multi_contig_cram(archive)
    with working_copies.working_copy_options(
        working_copies="always", working_copy_dir=ssd
    ):
        with ExitStack() as seed:
            cached_full = Path(
                working_copies.working_alignment(
                    seed, str(cram), access="concurrent-regions", scope_fraction=1.0
                )
            )
            assert cached_full.is_relative_to(ssd)

    called_samtools = False

    def fail_run(*_args: Any, **_kwargs: Any):
        nonlocal called_samtools
        called_samtools = True
        raise AssertionError("Should reuse cached full copy without running samtools")

    monkeypatch.setattr(core_utils, "run_command", fail_run)
    with (
        working_copies.working_copy_options(
            working_copies="auto", working_copy_dir=ssd
        ),
        ExitStack() as held,
    ):
        reused = working_copies.working_alignment_slice(
            held,
            str(cram),
            ["chrY"],
            reference=str(ref),
            access="sampled",
            lengths=lengths,
        )
        assert reused == str(cached_full)
        assert not called_samtools
        assert not list(ssd.glob(".wgse-slice-*"))


@needs_tools("samtools")
def test_working_alignment_slice_delegates_wide_scope_to_full_cache(disks) -> None:
    archive, ssd, *_ = disks
    cram, ref, lengths = _write_multi_contig_cram(archive)
    # chr1 + chr2 span 100,000 / 102,000 (~98% > 15% slice threshold).
    with (
        working_copies.working_copy_options(
            working_copies="auto", working_copy_dir=ssd
        ),
        ExitStack() as held,
    ):
        staged = Path(
            working_copies.working_alignment_slice(
                held,
                str(cram),
                ["chr1", "chr2"],
                reference=str(ref),
                access="concurrent-regions",
                scope_fraction=1.0,
                lengths=lengths,
            )
        )
        assert staged != cram
        assert staged.is_relative_to(ssd)
        assert staged.suffix == ".cram"
        assert len(list(working_copies.working_copy_caches())) == 1


@needs_tools("samtools")
@pytest.mark.parametrize("reason", ["never", "max-size", "free-space"])
def test_working_alignment_slice_respects_policy_and_ssd_budget(
    disks, reason: str
) -> None:
    archive, ssd, volumes, _ = disks
    cram, ref, lengths = _write_multi_contig_cram(archive)
    mode = "never" if reason == "never" else "auto"
    max_size = 1 / GIB if reason == "max-size" else 250.0
    if reason == "free-space":
        volumes.free[ssd] = 0.5
    with (
        working_copies.working_copy_options(
            working_copies=mode,
            working_copy_dir=ssd,
            working_copy_max_size=max_size,
        ),
        ExitStack() as held,
    ):
        selected = working_copies.working_alignment_slice(
            held,
            str(cram),
            ["chrY"],
            reference=str(ref),
            access="sampled",
            lengths=lengths,
        )
        assert selected == str(cram)
        assert not list(ssd.rglob("*.slice.bam"))


# --- ancestry/admixture SSD staging + slow-drive concurrency cap --------------


@needs_htslib
def test_ancestry_admixture_stages_slow_cram_and_caps_slow_fallback_workers(
    disks, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive, ssd, *_ = disks
    sample = build(archive / "ancestry-fixture", TRUTH, sites_per_contig=1100)
    monkeypatch.setattr(ancestry_reference, "SHA256", sample["sha256"])

    bam = reads_bam(sample, tmp_path / "source.bam", depth=6)
    ref = Path(sample["fasta"])
    cram = archive / "person.cram"
    run_command(["samtools", "view", "-C", "-T", str(ref), "-o", str(cram), str(bam)])
    run_command(["samtools", "index", str(cram)])

    seen_pileups: list[tuple[str, str]] = []
    seen_workers: list[int] = []
    real_popen = admixture.popen
    real_pool = admixture.ContextThreadPoolExecutor

    def spy_popen(cmd: list[str], *args: Any, **kwargs: Any):
        if len(cmd) >= 2 and cmd[0] == "bcftools" and cmd[1] == "mpileup":
            ref_arg = cmd[cmd.index("-f") + 1]
            reads_arg = cmd[-1]
            seen_pileups.append((reads_arg, ref_arg))
        return real_popen(cmd, *args, **kwargs)

    def spy_pool(max_workers: int, *args: Any, **kwargs: Any):
        seen_workers.append(max_workers)
        return real_pool(max_workers, *args, **kwargs)

    monkeypatch.setattr(admixture, "popen", spy_popen)
    monkeypatch.setattr(admixture, "ContextThreadPoolExecutor", spy_pool)

    # 1. With working_copies="auto" and a fast SSD, CRAM + reference stage to SSD
    #    and run at full multi-threaded concurrency.
    out_ssd = tmp_path / "out_ssd"
    with working_copies.working_copy_options(
        working_copies="auto", working_copy_dir=ssd
    ):
        result_ssd = api.ancestry.admixture(
            api.ancestry.AncestryAdmixtureParams(
                input=cram,
                ref=ref,
                outdir=out_ssd,
                build="hg38",
                threads=2,
                bootstrap=0,
            )
        )
    assert result_ssd.exit_code == 0, result_ssd.error
    assert seen_pileups
    assert all(Path(p).is_relative_to(ssd) for p, _ in seen_pileups)
    assert all(Path(r).is_relative_to(ssd) for _, r in seen_pileups)
    assert seen_workers == [2]
    assert ".wgse-working-copies" not in json.dumps(result_ssd.to_dict())
    assert str(cram) in {record.path for record in result_ssd.inputs}

    # 2. When reading directly from slow storage (working_copies="never"),
    #    workers are capped to 1 to avoid concurrent HDD head thrashing.
    seen_pileups.clear()
    seen_workers.clear()
    out_slow = tmp_path / "out_slow"
    with working_copies.working_copy_options(
        working_copies="never", working_copy_dir=ssd
    ):
        result_slow = api.ancestry.admixture(
            api.ancestry.AncestryAdmixtureParams(
                input=cram,
                ref=ref,
                outdir=out_slow,
                build="hg38",
                threads=4,
                bootstrap=0,
            )
        )
    assert result_slow.exit_code == 0, result_slow.error
    assert seen_pileups
    assert all(p == str(cram) for p, _ in seen_pileups)
    assert seen_workers == [1]


# --- qc/contamination SSD staging + slow-drive thread cap ---------------------


@needs_tools("samtools")
def test_qc_contamination_stages_to_ssd_and_caps_slow_threads(
    disks, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive, ssd, *_ = disks
    cram, ref, lengths = _write_multi_contig_cram(archive)
    outdir = tmp_path / "contam-out"
    outdir.mkdir()
    aln = Alignment(
        path=str(cram),
        lengths=lengths,
        build="hg38",
        chr_prefix=True,
        reference=str(ref),
        stem="sample",
        outdir=str(outdir),
        threads="4",
    )

    recorded_args: list[list[str]] = []

    def fake_run_command(
        cmd: list[str], *_args: Any, **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        recorded_args.append(list(cmd))
        out_prefix = Path(cmd[cmd.index("--Output") + 1])
        out_prefix.with_suffix(".selfSM").write_text(
            "SEQ_ID\t#SNPS\t#READS\tAVG_DP\tFREEMIX\nSAMPLE1\t10000\t50000\t15.0\t0.002\n",
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(
            cmd, 0, stdout="Version: 2.0.1\nTotal Number Markers: 10000\n", stderr=""
        )

    monkeypatch.setattr(qc_contamination, "run_command", fake_run_command)

    # Auto mode stages CRAM + reference onto SSD and keeps all 4 threads.
    work_ssd = tmp_path / "work_ssd"
    work_ssd.mkdir()
    with working_copies.working_copy_options(
        working_copies="auto", working_copy_dir=ssd
    ):
        estimate, _, _ = qc_contamination._estimate(
            ["vb2"], aln, "panel", str(work_ssd)
        )
    assert estimate.freemix == pytest.approx(0.002)
    args_ssd = recorded_args[-1]
    assert Path(args_ssd[args_ssd.index("--BamFile") + 1]).is_relative_to(ssd)
    assert Path(args_ssd[args_ssd.index("--Reference") + 1]).is_relative_to(ssd)
    assert args_ssd[args_ssd.index("--NumThread") + 1] == "4"

    # Direct slow-drive fallback caps VerifyBamID2 threads to 1.
    work_slow = tmp_path / "work_slow"
    work_slow.mkdir()
    with working_copies.working_copy_options(
        working_copies="never", working_copy_dir=ssd
    ):
        qc_contamination._estimate(["vb2"], aln, "panel", str(work_slow))
    args_slow = recorded_args[-1]
    assert args_slow[args_slow.index("--BamFile") + 1] == str(cram)
    assert args_slow[args_slow.index("--NumThread") + 1] == "1"

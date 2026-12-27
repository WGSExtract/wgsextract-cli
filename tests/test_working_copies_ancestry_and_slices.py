"""Tests for two-tier SSD staging on ancestry/admixture, targeted slices, and ZFS detection."""

from __future__ import annotations

import argparse
import copy
import gzip
import hashlib
import json
import random
import shutil
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import pytest

from tests.ancestry_helpers import build, reads_bam
from tests.disk_volumes import GIB, Volumes, fake_mountinfo
from tests.htslib_helpers import needs_htslib, needs_tools, sam_to_bam
from tests.session_probe_cache import install_session_probe_cache
from tests.test_ybrowse import mini_snapshot
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli import api
from wgsextract_cli.commands.ancestry import admixture
from wgsextract_cli.commands.health.common import Alignment
from wgsextract_cli.commands.qc import contamination as qc_contamination
from wgsextract_cli.core import (
    ancestry_reference,
    execution_context,
    storage_placement,
    working_copies,
    ybrowse,
)
from wgsextract_cli.core import drive_speed as drives
from wgsextract_cli.core import utils as core_utils
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.operation_signals import Cancelled, CancelToken
from wgsextract_cli.core.run_log import run_logging
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.ydna.yleaf_native import trees

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

TRUTH = [0.6, 0.3, 0.1, 0.0, 0.0, 0.0, 0.0]


@pytest.fixture(autouse=True)
def _fast_probes(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    install_session_probe_cache(monkeypatch, tmp_path_factory)


@pytest.fixture(scope="module")
def _cached_chry_ref(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """Build the 57 MB chrY FASTA + .fai once per pytest run across xdist workers."""
    cache_dir = shared_basetemp_cache(tmp_path_factory, "working_copies_chry_ref")
    cache_dir.mkdir(parents=True, exist_ok=True)
    ref = cache_dir / "ref.fa"
    fai = cache_dir / "ref.fa.fai"
    ready = cache_dir / "ready"
    if not (ready.is_file() and ref.is_file() and fai.is_file()):
        with build_lock(str(cache_dir / "ref.lock")):
            if not (ready.is_file() and ref.is_file() and fai.is_file()):
                chunk = b"A" * 100_000 + b"\n"
                full_chunks, remainder = divmod(ybrowse.Y_LENGTH, 100_000)
                tmp_ref = cache_dir / "ref.fa.tmp"
                with tmp_ref.open("wb") as stream:
                    stream.write(b">chrY\n")
                    for _ in range(full_chunks):
                        stream.write(chunk)
                    if remainder:
                        stream.write(b"A" * remainder + b"\n")
                tmp_ref.replace(ref)
                if _pysam is not None:
                    _pysam.faidx(str(ref))
                else:
                    run_command(["samtools", "faidx", str(ref)])
                ready.write_bytes(b"ok\n")
    return ref, fai


@pytest.fixture
def disks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    archive, ssd, app_data = (
        tmp_path / "archive",
        tmp_path / "ssd",
        tmp_path / "app-data",
    )
    archive.mkdir()
    ssd.mkdir()
    app_data.mkdir()
    monkeypatch.setattr(working_copies, "app_data_root", lambda: app_data)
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


def _write_multi_contig_cram(
    folder: Path, *, name: str = "sample", chry_reads: int = 2
) -> tuple[Path, Path, dict[str, int]]:
    """Create a small indexed multi-contig CRAM (chr1, chr2, chrY) with reads on each."""
    lengths = {"chr1": 49_000, "chr2": 49_000, "chrY": 2_000}
    ref = folder / f"{name}.ref.fa"
    ref.write_bytes(
        "".join(
            f">{contig}\n{'ACGT' * (length // 4)}\n"
            for contig, length in lengths.items()
        ).encode("ascii")
    )
    seq = "ACGT" * 25
    qual = "I" * len(seq)
    bases = "ACGT"
    rng = random.Random(42)
    chry_records: list[tuple[int, int, str, str]] = []
    for i in range(chry_reads):
        pos = 200 + (i % 1500)
        if chry_reads > 10:
            # Incompressible deterministic reads so dense chrY exceeds admitted slice cap.
            varied_seq = "".join(rng.choices(bases, k=len(seq)))
            varied_qual = "".join(chr(rng.randint(33, 73)) for _ in range(len(seq)))
        else:
            varied_seq, varied_qual = seq, qual
        chry_records.append((pos, i, varied_seq, varied_qual))

    cram = folder / f"{name}.cram"
    if _pysam is not None:
        _pysam.faidx(str(ref))
        header = {
            "HD": {"VN": "1.6", "SO": "coordinate"},
            "SQ": [{"SN": contig, "LN": length} for contig, length in lengths.items()],
            "RG": [{"ID": "rg1", "SM": "SAMPLE1"}],
        }
        chry_records.sort(key=lambda item: (item[0], item[1]))
        records: list[tuple[int, int, str, str, str]] = [
            (0, 1000, "r_chr1_1", seq, qual),
            (1, 2000, "r_chr2_1", seq, qual),
            *(
                (2, pos, f"r_chry_{i}", read_seq, read_qual)
                for pos, i, read_seq, read_qual in chry_records
            ),
        ]
        with _pysam.AlignmentFile(
            str(cram), "wc", header=header, reference_filename=str(ref)
        ) as out:
            for ref_id, pos, qname, read_seq, read_qual in records:
                seg = _pysam.AlignedSegment(out.header)
                seg.query_name = qname
                seg.flag = 0
                seg.reference_id = ref_id
                seg.reference_start = pos - 1
                seg.mapping_quality = 60
                seg.cigar = ((0, len(read_seq)),)
                seg.query_sequence = read_seq
                seg.query_qualities = _pysam.qualitystring_to_array(read_qual)
                seg.set_tag("RG", "rg1")
                out.write(seg)
        _pysam.index(str(cram))
        return cram, ref, lengths

    run_command(["samtools", "faidx", str(ref)])
    sam = folder / f"{name}.sam"
    lines = [
        "@HD\tVN:1.6\tSO:coordinate",
        *(f"@SQ\tSN:{contig}\tLN:{length}" for contig, length in lengths.items()),
        "@RG\tID:rg1\tSM:SAMPLE1",
        f"r_chr1_1\t0\tchr1\t1000\t60\t{len(seq)}M\t*\t0\t0\t{seq}\t{qual}\tRG:Z:rg1",
        f"r_chr2_1\t0\tchr2\t2000\t60\t{len(seq)}M\t*\t0\t0\t{seq}\t{qual}\tRG:Z:rg1",
        *(
            f"r_chry_{i}\t0\tchrY\t{pos}\t60\t{len(seq)}M\t*\t0\t0\t{read_seq}\t{read_qual}\tRG:Z:rg1"
            for pos, i, read_seq, read_qual in chry_records
        ),
    ]
    sam.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    bam = folder / f"{name}.unsorted.bam"
    sorted_bam = folder / f"{name}.sorted.bam"
    run_command(["samtools", "view", "-b", "-o", str(bam), str(sam)])
    run_command(["samtools", "sort", "-o", str(sorted_bam), str(bam)])
    run_command(
        ["samtools", "view", "-C", "-T", str(ref), "-o", str(cram), str(sorted_bam)]
    )
    run_command(["samtools", "index", str(cram)])
    sam.unlink()
    bam.unlink()
    sorted_bam.unlink()
    return cram, ref, lengths


def _install_yfull(library: Path, monkeypatch: pytest.MonkeyPatch, rows: str) -> None:
    files = {
        f"{build_id}/new_positions.txt": rows.encode() for build_id in ("hg38", "t2t")
    }
    meta = copy.deepcopy(trees.MANIFEST["trees"]["yfull"])
    meta["modules"]["positions"]["files"] = {
        name: {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        for name, data in files.items()
    }
    monkeypatch.setitem(trees.MANIFEST["trees"], "yfull", meta)
    root = trees.module_root("yfull", "positions", library)
    for name, data in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(data)


# --- ZFS & platform drive_speed classification --------------------------------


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


def test_zfs_ssd_pool_ignores_logs_cache_spares_but_inspects_special(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    # 1. SSD data vdevs + NVMe special + HDD logs/cache/spares -> fast.
    fast_status = (
        b"  pool: fastpool\n"
        b" state: ONLINE\n"
        b"config:\n"
        b"\n"
        b"\tNAME              STATE     READ WRITE CKSUM\n"
        b"\tfastpool          ONLINE       0     0     0\n"
        b"\t  mirror-0        ONLINE       0     0     0\n"
        b"\t    /dev/nvme0n1p1 ONLINE      0     0     0\n"
        b"\t    /dev/nvme1n1p1 ONLINE      0     0     0\n"
        b"\tlogs\n"
        b"\t  /dev/sda1       ONLINE       0     0     0\n"
        b"\tspecial\n"
        b"\t  /dev/nvme2n1p1  ONLINE       0     0     0\n"
        b"\tcache\n"
        b"\t  /dev/sdb1       ONLINE       0     0     0\n"
        b"\tspares\n"
        b"\t  /dev/sdc1       AVAIL\n"
        b"\n"
        b"errors: No known data errors\n"
    )
    inspected: list[str] = []

    def fake_cmd_fast(*argv: str) -> bytes:
        if argv[0] == "findmnt":
            return b"fastpool/data zfs\n"
        if Path(argv[0]).name == "zpool":
            return fast_status
        if argv[0] == "lsblk":
            disk = argv[-1]
            inspected.append(disk)
            if "nvme" in disk:
                return b"part 0 0 nvme\ndisk 0 0 nvme\n"
            return b"part 1 0 sata\ndisk 1 0 sata\n"
        return b""

    monkeypatch.setattr(drives, "command_bytes", fake_cmd_fast)
    assert drives.drive_speed(tmp_path) == "fast"
    assert inspected == ["/dev/nvme0n1p1", "/dev/nvme1n1p1", "/dev/nvme2n1p1"]

    # 2. SSD data vdevs + HDD special vdev appearing after logs -> slow.
    hdd_special_status = fast_status.replace(b"/dev/nvme2n1p1", b"/dev/sdd1")
    inspected.clear()

    def fake_cmd_special_hdd(*argv: str) -> bytes:
        if argv[0] == "findmnt":
            return b"fastpool/data zfs\n"
        if Path(argv[0]).name == "zpool":
            return hdd_special_status
        if argv[0] == "lsblk":
            disk = argv[-1]
            inspected.append(disk)
            if "nvme" in disk:
                return b"part 0 0 nvme\ndisk 0 0 nvme\n"
            return b"part 1 0 sata\ndisk 1 0 sata\n"
        return b""

    monkeypatch.setattr(drives, "command_bytes", fake_cmd_special_hdd)
    assert drives.drive_speed(tmp_path) == "slow"
    assert "/dev/sdd1" in inspected


def test_zfs_unclassified_file_vdev_in_special_returns_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    nvme_with_file_special = (
        b"  pool: fastpool\n"
        b" state: ONLINE\n"
        b"config:\n"
        b"\n"
        b"\tNAME              STATE     READ WRITE CKSUM\n"
        b"\tfastpool          ONLINE       0     0     0\n"
        b"\t  mirror-0        ONLINE       0     0     0\n"
        b"\t    /dev/nvme0n1p1 ONLINE      0     0     0\n"
        b"\tspecial\n"
        b"\t  /srv/special.vdev ONLINE     0     0     0\n"
        b"\n"
        b"errors: No known data errors\n"
    )

    def fake_cmd_nvme(*argv: str) -> bytes:
        if argv[0] == "findmnt":
            return b"fastpool/data zfs\n"
        if Path(argv[0]).name == "zpool":
            return nvme_with_file_special
        if argv[0] == "lsblk":
            return b"part 0 0 nvme\ndisk 0 0 nvme\n"
        return b""

    monkeypatch.setattr(drives, "command_bytes", fake_cmd_nvme)
    assert drives.drive_speed(tmp_path) == "unknown"

    # If another payload vdev is already proven slow, slow still wins over unknown.
    def fake_cmd_hdd(*argv: str) -> bytes:
        if argv[0] == "findmnt":
            return b"fastpool/data zfs\n"
        if Path(argv[0]).name == "zpool":
            return nvme_with_file_special
        if argv[0] == "lsblk":
            return b"part 1 0 sata\ndisk 1 0 sata\n"
        return b""

    monkeypatch.setattr(drives, "command_bytes", fake_cmd_hdd)
    assert drives.drive_speed(tmp_path) == "slow"


def test_zpool_binary_falls_back_to_sbin_when_not_on_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    real_is_file = Path.is_file
    monkeypatch.setattr(
        Path,
        "is_file",
        lambda self: self.as_posix() == "/usr/sbin/zpool" or real_is_file(self),
    )
    assert Path(drives._zpool_binary()).as_posix() == "/usr/sbin/zpool"


@pytest.mark.parametrize(
    ("platform", "probe_bytes"),
    [
        ("darwin", b""),
        ("darwin", b"<plist><dict>corrupt"),
        ("linux", b""),
        ("win32", b""),
        ("win32", b"{corrupt"),
    ],
)
def test_drive_speed_empty_or_invalid_probe_returns_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str, probe_bytes: bytes
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(Path, "drive", property(lambda _: "C:"))
    monkeypatch.setattr(storage_placement, "windows_remote_drive", lambda _: False)
    monkeypatch.setattr(drives, "command_bytes", lambda *_argv: probe_bytes)
    assert drives.drive_speed(tmp_path) == "unknown"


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
        [("chrY", 200), ("chrY", 300)], padding=200, lengths=lengths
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
            # Disposable slice stays invisible in persistent cache inventory.
            (cache,) = working_copies.working_copy_caches()
            assert cache.inventory() == []
            # Slice holds only the 2 chrY reads, not chr1 or chr2.
            count = run_command(
                ["samtools", "view", "-c", str(staged)], capture_output=True
            ).stdout.strip()
            assert count == "2"
            slice_dir = staged.parent.parent
            assert slice_dir.is_dir()
        # ExitStack cleanup removes the temporary SSD slice & pin completely.
        assert not staged.exists()
        assert not slice_dir.exists()
        assert not list(ssd.rglob("*.slice.bam"))
        assert not list(ssd.rglob("*.partial"))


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

    def fail_popen(*_args: Any, **_kwargs: Any):
        nonlocal called_samtools
        called_samtools = True
        raise AssertionError("Should reuse cached full copy without running samtools")

    monkeypatch.setattr(core_utils, "popen", fail_popen)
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
        assert not list(ssd.rglob("*.slice.bam"))


@needs_tools("samtools")
def test_working_alignment_slice_wide_scope_follows_full_copy_policy(disks) -> None:
    archive, ssd, *_ = disks
    cram, ref, lengths = _write_multi_contig_cram(archive)
    # chr1 + chr2 span 98,000 / 100,000 = 98% (> 15% slice cap, < 100% full scope).
    computed_scope = working_copies.regions_scope_fraction(["chr1", "chr2"], lengths)
    assert computed_scope == pytest.approx(0.98)
    # In auto mode without explicit scope_fraction=1.0, partial wide scopes do not
    # extract a throwaway slice and do not trigger a cold full copy.
    with (
        working_copies.working_copy_options(
            working_copies="auto", working_copy_dir=ssd
        ),
        ExitStack() as held,
    ):
        selected = working_copies.working_alignment_slice(
            held,
            str(cram),
            ["chr1", "chr2"],
            reference=str(ref),
            access="concurrent-regions",
            lengths=lengths,
        )
        assert selected == str(cram)
        assert not list(ssd.rglob("*.slice.bam"))
        assert list(working_copies.working_copy_caches()) == []

    # Under working_copies="always", wide scope delegates to the reusable full cache.
    with (
        working_copies.working_copy_options(
            working_copies="always", working_copy_dir=ssd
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
                lengths=lengths,
            )
        )
        assert staged != cram
        assert staged.is_relative_to(ssd)
        assert staged.suffix == ".cram"
        (cache,) = working_copies.working_copy_caches()
        assert len(cache.inventory()) == 1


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


@needs_tools("samtools")
def test_working_alignment_slice_aborts_and_discards_on_oversized_overflow(
    disks,
) -> None:
    archive, ssd, *_ = disks
    # Pack 4,000 high-entropy reads onto chrY (~4% of contig length, >200 KiB BAM)
    # so the extracted BAM exceeds the admitted ~64 KiB budget mid-stream.
    cram, ref, lengths = _write_multi_contig_cram(
        archive, name="dense", chry_reads=4_000
    )
    with (
        working_copies.working_copy_options(
            working_copies="auto", working_copy_dir=ssd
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
            indexed=True,
        )
        assert selected == str(cram)
        assert not list(ssd.rglob("*.slice.bam"))
        assert not list(ssd.rglob("*.partial"))


@needs_tools("samtools")
def test_working_alignment_slice_aborts_on_index_overflow_without_exceeding_budget(
    disks, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive, ssd, *_ = disks
    cram, ref, lengths = _write_multi_contig_cram(archive)
    admitted_cap = 64 * 1024  # small-file floor for this ~1 KiB CRAM
    real_popen = core_utils.popen
    real_open = Path.open
    bytes_written: dict[str, int] = {"total": 0, "peak": 0}

    class _CountingWriter:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def write(self, data: bytes) -> int:
            bytes_written["total"] += len(data)
            bytes_written["peak"] = max(bytes_written["peak"], bytes_written["total"])
            return self._inner.write(data)

        def __enter__(self) -> _CountingWriter:
            self._inner.__enter__()
            return self

        def __exit__(self, *exc: Any) -> Any:
            return self._inner.__exit__(*exc)

    def spy_open(self: Path, mode: str = "r", *args: Any, **kwargs: Any):
        handle = real_open(self, mode, *args, **kwargs)
        if (
            "wb" in mode
            and self.is_relative_to(ssd)
            and self.name.endswith((".slice.bam", ".slice.bam.bai"))
        ):
            return _CountingWriter(handle)
        return handle

    def oversized_index_popen(cmd: list[str], *args: Any, **kwargs: Any):
        if len(cmd) >= 2 and Path(cmd[0]).name == "samtools" and cmd[1] == "index":
            # Stream 208 KiB of index bytes in 16 KiB chunks to exceed the 64 KiB cap.
            script = (
                "import sys\n"
                "chunk = b'X' * 16384\n"
                "for _ in range(13):\n"
                "    sys.stdout.buffer.write(chunk)\n"
                "    sys.stdout.buffer.flush()\n"
            )
            return subprocess.Popen(
                [sys.executable, "-c", script],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        return real_popen(cmd, *args, **kwargs)

    monkeypatch.setattr(Path, "open", spy_open)
    monkeypatch.setattr(core_utils, "popen", oversized_index_popen)
    with (
        working_copies.working_copy_options(
            working_copies="auto", working_copy_dir=ssd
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
            indexed=True,
        )
        assert selected == str(cram)
        assert 0 < bytes_written["peak"] <= admitted_cap
        assert not list(ssd.rglob("*.slice.bam"))
        assert not list(ssd.rglob("*.slice.bam.bai"))
        assert not list(ssd.rglob("*.partial"))


@needs_tools("samtools")
def test_working_alignment_slice_cleans_up_on_index_failure_and_cancellation(
    disks, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive, ssd, *_ = disks
    cram, ref, lengths = _write_multi_contig_cram(archive)
    real_popen = core_utils.popen

    # 1. Index failure after BAM is written discards the partial slice & pin.
    def fail_index_popen(cmd: list[str], *args: Any, **kwargs: Any):
        if len(cmd) >= 2 and Path(cmd[0]).name == "samtools" and cmd[1] == "index":
            return subprocess.Popen(
                [sys.executable, "-c", "import sys; sys.exit(1)"],
                stdout=kwargs.get("stdout", subprocess.PIPE),
                stderr=kwargs.get("stderr", subprocess.DEVNULL),
            )
        return real_popen(cmd, *args, **kwargs)

    monkeypatch.setattr(core_utils, "popen", fail_index_popen)
    with (
        working_copies.working_copy_options(
            working_copies="auto", working_copy_dir=ssd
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
            indexed=True,
        )
        assert selected == str(cram)
        assert not list(ssd.rglob("*.slice.bam"))
        assert not list(ssd.rglob("*.partial"))

    # 2. Cancellation during streaming terminates samtools and cleans up.
    token = CancelToken()

    def cancel_on_view_popen(cmd: list[str], *args: Any, **kwargs: Any):
        proc = real_popen(cmd, *args, **kwargs)
        if len(cmd) >= 2 and Path(cmd[0]).name == "samtools" and cmd[1] == "view":
            token.cancel()
        return proc

    monkeypatch.setattr(core_utils, "popen", cancel_on_view_popen)
    with (
        working_copies.working_copy_options(
            working_copies="auto", working_copy_dir=ssd
        ),
        execution_context.bound(cancel=token),
        ExitStack() as held,
    ):
        with pytest.raises(Cancelled):
            working_copies.working_alignment_slice(
                held,
                str(cram),
                ["chrY"],
                reference=str(ref),
                access="sampled",
                lengths=lengths,
                indexed=True,
            )
    assert not list(ssd.rglob("*.slice.bam"))
    assert not list(ssd.rglob("*.partial"))


@needs_tools("samtools")
def test_working_alignment_slice_volume_locked_concurrent_admission(disks) -> None:
    archive, ssd, volumes, _ = disks
    cram1, ref1, lengths1 = _write_multi_contig_cram(archive, name="one")
    cram2, ref2, lengths2 = _write_multi_contig_cram(archive, name="two")
    root_a, root_b = ssd / "rootA", ssd / "rootB"
    root_a.mkdir()
    root_b.mkdir()
    # Leave room for only one job's 600 MiB disk reserve + slice + 1 GiB headroom.
    volumes.free[ssd] = 1.9
    disk = [(str(ssd / "out"), int(0.6 * GIB))]

    with ExitStack() as job1, ExitStack() as job2:
        with working_copies.working_copy_options(
            working_copies="auto", working_copy_dir=root_a
        ):
            staged1 = Path(
                working_copies.working_alignment_slice(
                    job1,
                    str(cram1),
                    ["chrY"],
                    reference=str(ref1),
                    access="sampled",
                    lengths=lengths1,
                    disk=disk,
                )
            )
            assert staged1.is_relative_to(root_a)

        # Peer root on the same volume sees job1's published reservation and refuses.
        with working_copies.working_copy_options(
            working_copies="auto", working_copy_dir=root_b
        ):
            refused = working_copies.working_alignment_slice(
                job2,
                str(cram2),
                ["chrY"],
                reference=str(ref2),
                access="sampled",
                lengths=lengths2,
                disk=disk,
            )
            assert refused == str(cram2)
            assert not list(root_b.rglob("*.slice.bam"))

        # Releasing job1 frees its volume claim so job2 is admitted.
        job1.close()
        with working_copies.working_copy_options(
            working_copies="auto", working_copy_dir=root_b
        ):
            staged2 = Path(
                working_copies.working_alignment_slice(
                    job2,
                    str(cram2),
                    ["chrY"],
                    reference=str(ref2),
                    access="sampled",
                    lengths=lengths2,
                    disk=disk,
                )
            )
            assert staged2.is_relative_to(root_b)


@needs_tools("samtools")
def test_working_alignment_slice_fails_closed_when_claims_unreadable(
    disks, tmp_path: Path
) -> None:
    archive, ssd, *_ = disks
    cram, ref, lengths = _write_multi_contig_cram(archive)
    # Seed the volume registry then corrupt it so claim inspection raises ValueError.
    with (
        working_copies.working_copy_options(
            working_copies="auto", working_copy_dir=ssd
        ),
        ExitStack() as seed,
    ):
        assert Path(
            working_copies.working_alignment_slice(
                seed,
                str(cram),
                ["chrY"],
                reference=str(ref),
                access="sampled",
                lengths=lengths,
            )
        ).is_relative_to(ssd)

    state = tmp_path / "app-data" / "state" / "working-copy-reservations-v1"
    registries = [
        item
        for item in state.iterdir()
        if item.is_file() and not item.name.endswith(".guard")
    ]
    assert registries
    for reg in registries:
        reg.write_text("{corrupt json", encoding="utf-8")

    with (
        working_copies.working_copy_options(
            working_copies="auto", working_copy_dir=ssd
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


@needs_tools("samtools")
@pytest.mark.parametrize(
    "bad_metadata",
    [
        {"source": "slice:x", "files": [{"name": "slice.bam", "size": -1024}]},
        {"source": "slice:x"},
        {"source": "slice:x", "files": []},
        {
            "source": "slice:x",
            "files": [{"name": "slice.bam", "size": 1024}],
            "state": [],
        },
        {"source": "slice:x", "files": [{"name": "slice.bam", "size": True}]},
        "not-a-dict",
    ],
)
def test_working_alignment_slice_rejects_corrupt_pinned_partial_claims(
    disks, bad_metadata: Any
) -> None:
    archive, ssd, *_ = disks
    cram1, ref1, lengths1 = _write_multi_contig_cram(archive, name="peer")
    cram2, ref2, lengths2 = _write_multi_contig_cram(archive, name="victim")
    root_a, root_b = ssd / "rootA", ssd / "rootB"
    root_a.mkdir()
    root_b.mkdir()

    with ExitStack() as job1, ExitStack() as job2:
        with working_copies.working_copy_options(
            working_copies="auto", working_copy_dir=root_a
        ):
            staged1 = Path(
                working_copies.working_alignment_slice(
                    job1,
                    str(cram1),
                    ["chrY"],
                    reference=str(ref1),
                    access="sampled",
                    lengths=lengths1,
                )
            )
            assert staged1.is_relative_to(root_a)

        # Corrupt job1's live pinned .partial/bundle.json while job1 holds its lock.
        meta_path = staged1.parent.parent / "bundle.json"
        meta_path.write_text(json.dumps(bad_metadata), encoding="utf-8")

        with working_copies.working_copy_options(
            working_copies="auto", working_copy_dir=root_b
        ):
            selected = working_copies.working_alignment_slice(
                job2,
                str(cram2),
                ["chrY"],
                reference=str(ref2),
                access="sampled",
                lengths=lengths2,
            )
            assert selected == str(cram2)
            assert not list(root_b.rglob("*.slice.bam"))


@needs_tools("samtools")
def test_completed_resident_slice_not_double_counted_against_disk_free(disks) -> None:
    archive, ssd, volumes, _ = disks
    cram1, ref1, lengths1 = _write_multi_contig_cram(archive, name="first")
    cram2, ref2, lengths2 = _write_multi_contig_cram(archive, name="second")
    cram3, ref3, lengths3 = _write_multi_contig_cram(archive, name="third")
    root_a = ssd / "rootA"
    root_a.mkdir()

    with ExitStack() as job1, ExitStack() as job2, ExitStack() as job3:
        with working_copies.working_copy_options(
            working_copies="auto", working_copy_dir=root_a
        ):
            staged1 = Path(
                working_copies.working_alignment_slice(
                    job1,
                    str(cram1),
                    ["chrY"],
                    reference=str(ref1),
                    access="sampled",
                    lengths=lengths1,
                )
            )
            assert staged1.is_relative_to(root_a)

        # Verify the completed slice was marked resident on disk.
        meta_path = staged1.parent.parent / "bundle.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert meta["state"] == "resident"
        # Simulate a 400 MiB already-resident slice whose bytes are already reflected
        # in disk_usage.free (1.25 GiB free: fits job2 + 1 GiB headroom, would fail if
        # 400 MiB were subtracted a second time).
        meta["files"][0]["size"] = int(0.4 * GIB)
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        volumes.free[ssd] = 1.25

        with working_copies.working_copy_options(
            working_copies="auto", working_copy_dir=root_a, working_copy_max_size=250.0
        ):
            staged2 = Path(
                working_copies.working_alignment_slice(
                    job2,
                    str(cram2),
                    ["chrY"],
                    reference=str(ref2),
                    access="sampled",
                    lengths=lengths2,
                )
            )
            assert staged2.is_relative_to(root_a)

        # Resident slice bytes STILL count against working_copy_max_size (0.35 GiB < 0.40 GiB).
        with working_copies.working_copy_options(
            working_copies="auto", working_copy_dir=root_a, working_copy_max_size=0.35
        ):
            refused = working_copies.working_alignment_slice(
                job3,
                str(cram3),
                ["chrY"],
                reference=str(ref3),
                access="sampled",
                lengths=lengths3,
            )
            assert refused == str(cram3)


@needs_tools("samtools")
def test_working_alignment_slice_handles_nonexistent_working_copy_dir(disks) -> None:
    archive, ssd, volumes, _ = disks
    cram, ref, lengths = _write_multi_contig_cram(archive)
    missing_dir = ssd / "nested" / "not-created-yet"
    assert not missing_dir.exists()

    # 1. Insufficient free space on ancestor volume: fails without creating the directory.
    volumes.free[ssd] = 0.5
    with (
        working_copies.working_copy_options(
            working_copies="auto", working_copy_dir=missing_dir
        ),
        ExitStack() as held,
    ):
        assert working_copies.working_alignment_slice(
            held,
            str(cram),
            ["chrY"],
            reference=str(ref),
            access="sampled",
            lengths=lengths,
        ) == str(cram)
    assert not (ssd / "nested").exists()

    # 2. Sufficient free space on ancestor volume: creates cache cleanly and extracts slice.
    volumes.free[ssd] = 100
    with (
        working_copies.working_copy_options(
            working_copies="auto", working_copy_dir=missing_dir
        ),
        ExitStack() as held,
    ):
        staged = Path(
            working_copies.working_alignment_slice(
                held,
                str(cram),
                ["chrY"],
                reference=str(ref),
                access="sampled",
                lengths=lengths,
            )
        )
        assert staged.is_relative_to(missing_dir)
        assert staged.is_file()
    assert not staged.exists()


# --- ancestry/admixture staging, provenance, & split-budget worker cap --------


@needs_htslib
def test_ancestry_admixture_stages_slow_cram_normalizes_provenance_and_caps_slow_workers(
    disks, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive, ssd, *_ = disks
    # This test exercises staging, provenance and concurrency, not the ancestry
    # estimator's minimum evidence requirement.
    monkeypatch.setattr(admixture, "MIN_SITES", 200)
    sample = build(
        archive / "ancestry-fixture",
        TRUTH,
        contigs=("chr1", "chr2"),
        length=30_000,
        sites_per_contig=105,
    )
    monkeypatch.setattr(ancestry_reference, "SHA256", sample["sha256"])

    bam = reads_bam(sample, tmp_path / "source.bam", depth=1)
    ref = Path(sample["fasta"])
    cram = archive / "person.cram"
    if _pysam is not None:
        with (
            _pysam.AlignmentFile(str(bam), "rb") as src,
            _pysam.AlignmentFile(
                str(cram), "wc", template=src, reference_filename=str(ref)
            ) as dst,
        ):
            for read in src:
                dst.write(read)
        _pysam.index(str(cram))
    else:
        run_command(
            ["samtools", "view", "-C", "-T", str(ref), "-o", str(cram), str(bam)]
        )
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

    # 1. Auto mode stages CRAM + reference onto SSD, runs at full concurrency,
    #    and keeps ephemeral SSD paths out of both result JSON and .provenance.json.
    out_ssd = tmp_path / "out_ssd"
    run_log_path = tmp_path / "ancestry.log"
    log_args = argparse.Namespace(
        log_file=str(run_log_path), log_dir=None, ref=str(ref), _command="ancestry"
    )
    with (
        run_logging(log_args, ["wgsextract", "ancestry", "admixture", "-i", str(cram)]),
        working_copies.working_copy_options(
            working_copies="auto", working_copy_dir=ssd
        ),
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

    provenance_text = Path(f"{run_log_path}.provenance.json").read_text(
        encoding="utf-8"
    )
    assert ".wgse-working-copies" not in provenance_text
    assert ".slice.bam" not in provenance_text
    provenance = json.loads(provenance_text)
    mpileup_cmds = [
        cmd
        for cmd in provenance["commands"]
        if len(cmd) >= 2 and Path(cmd[0]).name == "bcftools" and cmd[1] == "mpileup"
    ]
    assert mpileup_cmds
    assert all(cmd[-1] == str(cram) for cmd in mpileup_cmds)
    assert all(cmd[cmd.index("-f") + 1] == str(ref) for cmd in mpileup_cmds)

    # 2. Split-budget fallback: CRAM fits in working_copy_max_size, but the larger
    #    reference FASTA stays on slow archive -> workers must still cap to 1!
    seen_pileups.clear()
    seen_workers.clear()
    cram_bundle_bytes = cram.stat().st_size + Path(f"{cram}.crai").stat().st_size
    ref_bundle_bytes = ref.stat().st_size + Path(f"{ref}.fai").stat().st_size
    assert ref_bundle_bytes > cram_bundle_bytes
    split_cap_gib = (
        cram_bundle_bytes + (ref_bundle_bytes - cram_bundle_bytes) // 2
    ) / GIB
    split_ssd = ssd / "split-budget"
    split_ssd.mkdir()
    out_split = tmp_path / "out_split"
    with working_copies.working_copy_options(
        working_copies="auto",
        working_copy_dir=split_ssd,
        working_copy_max_size=split_cap_gib,
    ):
        result_split = api.ancestry.admixture(
            api.ancestry.AncestryAdmixtureParams(
                input=cram,
                ref=ref,
                outdir=out_split,
                build="hg38",
                threads=4,
                bootstrap=0,
            )
        )
    assert result_split.exit_code == 0, result_split.error
    assert seen_pileups
    assert all(Path(p).is_relative_to(split_ssd) for p, _ in seen_pileups)
    assert all(r == str(ref) for _, r in seen_pileups)
    assert seen_workers == [1]

    # 3. Direct slow-drive fallback (working_copies="never"): caps workers to 1.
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


# --- lineage y-private published VCF header + provenance ----------------------


@needs_htslib
@pytest.mark.parametrize("with_sm", [True, False])
def test_lineage_y_private_published_vcf_header_restores_archive_identity(
    disks,
    _cached_chry_ref: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    with_sm: bool,
) -> None:
    archive, ssd, *_ = disks
    library = tmp_path / "library"
    monkeypatch.setitem(settings, "reference_library", str(library))
    novel = 7_000_011
    ybrowse.install_snapshot(
        library,
        mini_snapshot(
            tmp_path / "ybrowse.vcf",
            [f"chrY\t{novel + 500}\tSYN_KNOWN\tA\tC\t.\t.\tHG=R-K;AA=A\tGT\t0"],
        ),
    )
    _install_yfull(library, monkeypatch, f"Y\tYF1\tR-YF1\t{novel + 900}\tA->G\tA\tG\n")

    cached_ref, cached_fai = _cached_chry_ref
    ref = archive / "ref.fa"
    # Give chr1 a full GRCh38-like length in header via FASTA so chrY is <=15% of genome.
    chr1_len = 500_000_000
    shutil.copy2(cached_ref, ref)
    shutil.copy2(cached_fai, Path(f"{ref}.fai"))

    seq = "A" * 10 + "T" + "A" * 9
    sam_lines = [
        f"@SQ\tSN:chr1\tLN:{chr1_len}",
        f"@SQ\tSN:chrY\tLN:{ybrowse.Y_LENGTH}",
        *(["@RG\tID:rg1\tSM:SAMPLE_Y"] if with_sm else []),
        *(
            f"r{i}\t{16 if i % 2 else 0}\tchrY\t{novel - 10}\t60\t20M\t*\t0\t0\t{seq}\t{'I' * 20}"
            + ("\tRG:Z:rg1" if with_sm else "")
            for i in range(25)
        ),
    ]
    bam = Path(sam_to_bam(sam_lines, archive / f"y_sample_{with_sm}.bam"))
    outdir = tmp_path / f"ypriv_out_{with_sm}"
    log_path = tmp_path / f"ypriv_{with_sm}.log"
    log_args = argparse.Namespace(
        log_file=str(log_path), log_dir=None, ref=str(ref), _command="lineage y-private"
    )
    with (
        run_logging(log_args, ["wgsextract", "lineage", "y-private", "-i", str(bam)]),
        working_copies.working_copy_options(
            working_copies="auto", working_copy_dir=ssd
        ),
    ):
        result = api.lineage.y_private(
            api.lineage.YPrivateParams(input=bam, ref=ref, outdir=outdir, force=True)
        )
    assert result.exit_code == 0, result.error
    vcf_path = Path(
        next(out.path for out in result.outputs if out.role == "y_private_vcf")
    )
    with gzip.open(vcf_path, "rt", encoding="utf-8") as stream:
        header_lines = [line for line in stream if line.startswith("#")]
    header_text = "".join(header_lines)
    assert ".wgse-working-copies" not in header_text
    assert ".slice.bam" not in header_text
    assert ".partial" not in header_text
    assert any(
        line.startswith(("##bcftoolsCommand=mpileup", "##bcftools_mpileupCommand="))
        and str(bam) in line
        for line in header_lines
    )
    columns = (
        next(line for line in header_lines if line.startswith("#CHROM\t"))
        .rstrip("\r\n")
        .split("\t")
    )
    expected_sample = "SAMPLE_Y" if with_sm else str(bam)
    assert columns[9] == expected_sample

    provenance_text = Path(f"{log_path}.provenance.json").read_text(encoding="utf-8")
    assert ".wgse-working-copies" not in provenance_text
    assert ".slice.bam" not in provenance_text
    assert ".partial" not in provenance_text


# --- qc/contamination SSD staging + split-budget + slow-drive thread cap ------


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

    # 1. Auto mode stages CRAM + reference onto SSD and keeps all 4 threads.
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

    # 2. Split-budget: CRAM fits on SSD but larger reference stays on slow archive
    #    -> threads must cap to 1!
    cram_bytes = cram.stat().st_size + Path(f"{cram}.crai").stat().st_size
    ref_bytes = ref.stat().st_size + Path(f"{ref}.fai").stat().st_size
    assert ref_bytes > cram_bytes
    split_ssd = ssd / "contam-split"
    split_ssd.mkdir()
    work_split = tmp_path / "work_split"
    work_split.mkdir()
    with working_copies.working_copy_options(
        working_copies="auto",
        working_copy_dir=split_ssd,
        working_copy_max_size=(cram_bytes + (ref_bytes - cram_bytes) // 2) / GIB,
    ):
        qc_contamination._estimate(["vb2"], aln, "panel", str(work_split))
    args_split = recorded_args[-1]
    assert Path(args_split[args_split.index("--BamFile") + 1]).is_relative_to(split_ssd)
    assert args_split[args_split.index("--Reference") + 1] == str(ref)
    assert args_split[args_split.index("--NumThread") + 1] == "1"

    # 3. Direct slow-drive fallback caps VerifyBamID2 threads to 1.
    work_slow = tmp_path / "work_slow"
    work_slow.mkdir()
    with working_copies.working_copy_options(
        working_copies="never", working_copy_dir=ssd
    ):
        qc_contamination._estimate(["vb2"], aln, "panel", str(work_slow))
    args_slow = recorded_args[-1]
    assert args_slow[args_slow.index("--BamFile") + 1] == str(cram)
    assert args_slow[args_slow.index("--NumThread") + 1] == "1"


@needs_tools("samtools", "bcftools")
def test_lineage_mt_restores_archive_sample_identity_for_staged_alignment_without_sm(
    disks, tmp_path: Path
) -> None:
    """Staged mtDNA alignments lacking @RG SM must not leak temp SSD paths as SampleID."""
    from wgsextract_cli.commands import lineage as lineage_cmd
    from wgsextract_cli.core.vcf_samples import list_samples

    archive, ssd, *_ = disks
    # Create an indexed BAM on slow storage with NO @RG SM header tag.
    ref = archive / "mt_ref.fa"
    seq = "ACGT" * 250
    ref.write_bytes(f">chrM\n{seq}\n".encode())
    archive_bam = archive / "byron_no_sm.bam"
    if _pysam is not None:
        _pysam.faidx(str(ref))
        mt_header = {
            "HD": {"VN": "1.6", "SO": "coordinate"},
            "SQ": [{"SN": "chrM", "LN": len(seq)}],
        }
        with _pysam.AlignmentFile(str(archive_bam), "wb", header=mt_header) as out:
            seg = _pysam.AlignedSegment(out.header)
            seg.query_name = "r1"
            seg.flag = 0
            seg.reference_id = 0
            seg.reference_start = 0
            seg.mapping_quality = 60
            seg.cigar = ((0, 40),)
            seg.query_sequence = seq[:40]
            seg.query_qualities = _pysam.qualitystring_to_array("I" * 40)
            out.write(seg)
        _pysam.index(str(archive_bam))
    else:
        subprocess.run(["samtools", "faidx", str(ref)], check=True)
        sam = (
            "@HD\tVN:1.6\tSO:coordinate\n"
            f"@SQ\tSN:chrM\tLN:{len(seq)}\n"
            f"r1\t0\tchrM\t1\t60\t40M\t*\t0\t0\t{seq[:40]}\t{'I' * 40}\n"
        )
        subprocess.run(
            ["samtools", "view", "-b", "-o", str(archive_bam), "-"],
            input=sam.encode(),
            check=True,
        )
        subprocess.run(["samtools", "index", str(archive_bam)], check=True)

    work = tmp_path / "mt_work"
    work.mkdir()
    calls = str(work / "calls.vcf.gz")
    with ExitStack() as copies:
        with working_copies.working_copy_options(
            working_copies="auto", working_copy_dir=ssd
        ):
            staged = working_copies.working_alignment_slice(
                copies,
                str(archive_bam),
                ["chrM"],
                reference=str(ref),
                access="sampled",
                scope_fraction=0.001,
                lengths={"chrM": len(seq)},
                indexed=True,
            )
            assert staged != str(archive_bam)
            assert Path(staged).is_relative_to(ssd)
            lineage_cmd.run_pipeline(
                [
                    [
                        "bcftools",
                        "mpileup",
                        "-Ou",
                        "-r",
                        "chrM",
                        "-f",
                        str(ref),
                        staged,
                    ],
                    ["bcftools", "call", "--ploidy", "1", "-m", "-Oz", "-o", calls],
                ],
                stdout=subprocess.DEVNULL,
                description="Test mt calling",
            )
            assert list_samples(calls) == [staged]
            lineage_cmd._restore_staged_vcf_sample(
                calls, staged, str(archive_bam), work
            )

    samples = list_samples(calls)
    assert samples == [str(archive_bam)]
    assert str(ssd) not in samples[0]
    assert ".slice.bam" not in samples[0]

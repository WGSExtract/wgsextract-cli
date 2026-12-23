"""SSD working copies preserve the archive's identity and stay disposable."""

import ast
import gzip
import json
import os
import plistlib
import stat
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace

import pytest

from tests.disk_volumes import GIB, Volumes, fake_mountinfo
from tests.htslib_helpers import needs_htslib, needs_tools, snp_sample, vcf_calls
from tests.lineage_test_helpers import snp_bam_sample
from tests.server_contract_validation import validate
from tests.server_helpers import Client, _serve, ensure_wgsextractd_binary
from tests.test_chunked_realign import ont as ont
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli.api import call as call_api
from wgsextract_cli.api import library, qc, reads
from wgsextract_cli.api import library as sample_api
from wgsextract_cli.core import drive_speed as drives
from wgsextract_cli.core import (
    execution_context,
    storage_placement,
    working_copies,
)
from wgsextract_cli.core.config import scoped_config
from wgsextract_cli.core.operation_signals import Cancelled, CancelToken
from wgsextract_cli.core.result_files import fingerprint
from wgsextract_cli.core.settings_schema import StorageSettings
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.main import main

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")


def _vcf_header_lines(path: Path) -> list[str]:
    lines: list[str] = []
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        for line in stream:
            if not line.startswith("#"):
                break
            lines.append(line.rstrip("\r\n"))
    return lines


def _vcf_samples(path: Path) -> list[str]:
    for line in _vcf_header_lines(path):
        if line.startswith("#CHROM\t"):
            return line.split("\t")[9:]
    return []


@pytest.fixture
def disks(tmp_path, monkeypatch):
    source, ssd = tmp_path / "archive", tmp_path / "ssd"
    source.mkdir()
    ssd.mkdir()
    volumes = Volumes(monkeypatch)
    fake_mountinfo(monkeypatch)
    volumes.free.update({source: 100, ssd: 100})
    speeds = {source: "slow", ssd: "fast"}

    def speed(path):
        return next(
            (kind for base, kind in speeds.items() if path.is_relative_to(base)),
            "unknown",
        )

    monkeypatch.setattr(working_copies, "drive_speed", speed)
    return source, ssd, volumes, speeds


def _sample(source: Path, name: str = "sample") -> Path:
    bam = source / f"{name}.bam"
    bam.write_bytes(b"fixture" * 100)
    bam.with_suffix(".bai").write_bytes(b"index")
    return bam


def _config(tmp_path: Path, ssd: Path, mode: str = "auto") -> Path:
    path = tmp_path / "working.toml"
    path.write_text(
        f'state_directory = "{(tmp_path / "state").as_posix()}"\n'
        f'mygenomes_library = "{(tmp_path / "library").as_posix()}"\n'
        f'network_mode = "off"\n[storage]\nworking_copies = "{mode}"\n'
        f'working_copy_dir = "{ssd.as_posix()}"\n',
        encoding="utf-8",
    )
    return path


@pytest.mark.parametrize(
    ("mode", "speed", "stages"),
    [
        ("auto", "slow", True),
        ("auto", "fast", False),
        ("auto", "unknown", False),
        ("always", "unknown", True),
        ("never", "slow", False),
    ],
)
def test_2082_stage_only_eligible_source(disks, mode, speed, stages):
    archive, ssd, _, speeds = disks
    speeds[archive] = speed
    source = _sample(archive)
    with (
        working_copies.working_copy_options(working_copies=mode, working_copy_dir=ssd),
        ExitStack() as held,
    ):
        staged = Path(
            working_copies.working_alignment(
                held, str(source), access="concurrent-regions", scope_fraction=1.0
            )
        )
        assert (staged != source) is stages
        if stages:
            assert staged.read_bytes() == source.read_bytes()
            assert staged.with_suffix(".bai").read_bytes() == b"index"
            assert staged.stat().st_mtime_ns == source.stat().st_mtime_ns
        else:
            assert not list(ssd.iterdir())


@pytest.mark.parametrize(
    ("attributes", "cached"), [(None, True), (stat.FILE_ATTRIBUTE_REPARSE_POINT, False)]
)
def test_2082_cache_checks_optional_windows_directory_attributes(
    disks, monkeypatch, attributes, cached
):
    archive, ssd, *_ = disks
    source = _sample(archive)
    root = working_copies.WorkingCopyCache(ssd, StorageSettings()).root
    real_lstat = Path.lstat

    def lstat(path):
        info = real_lstat(path)
        if path == root:
            return SimpleNamespace(
                st_mode=info.st_mode, st_uid=info.st_uid, st_file_attributes=attributes
            )
        return info

    monkeypatch.setattr(Path, "lstat", lstat)
    with (
        working_copies.working_copy_options(
            working_copy_dir=ssd, working_copies="always"
        ),
        ExitStack() as held,
    ):
        selected = working_copies.working_alignment(held, str(source), access="sampled")
        assert (selected != str(source)) is cached
        assert bool(list(working_copies.working_copy_caches())) is cached


@pytest.mark.parametrize(
    ("access", "fraction", "copies"),
    [
        ("concurrent-regions", 0.10, False),
        ("concurrent-regions", 0.99, False),
        ("multi-pass", None, False),
        ("sampled", 1.0, False),
        ("sequential-once", 1.0, False),
        ("multi-pass", 1.0, True),
    ],
)
def test_2082_auto_requires_full_heavy_read_plan(disks, access, fraction, copies):
    archive, ssd, *_ = disks
    source = _sample(archive)
    with working_copies.working_copy_options(working_copy_dir=ssd), ExitStack() as held:
        selected = working_copies.working_alignment(
            held, str(source), access=access, scope_fraction=fraction
        )
    assert (selected != str(source)) is copies
    assert bool(list(ssd.rglob(source.name))) is copies


def test_2082_auto_leaves_headroom_after_copy_and_job_estimate(disks):
    archive, ssd, volumes, _ = disks
    source = _sample(archive)
    volumes.free[ssd] = 1.25
    with working_copies.working_copy_options(working_copy_dir=ssd), ExitStack() as held:
        selected = working_copies.working_alignment(
            held,
            str(source),
            access="multi-pass",
            scope_fraction=1.0,
            disk=[(str(ssd / "job"), GIB // 2)],
        )
    assert selected == str(source)
    assert not list(ssd.rglob(source.name))


@pytest.mark.parametrize("reason", ["same-device", "unknown-destination", "job-space"])
def test_2082_unsafe_cache_placement_preserves_archive(disks, reason):
    archive, ssd, volumes, speeds = disks
    source = _sample(archive)
    if reason == "same-device":
        del volumes.free[ssd], volumes.free[archive]
    elif reason == "unknown-destination":
        speeds[ssd] = "unknown"
    else:
        volumes.free[ssd] = 0.001
    with (
        working_copies.working_copy_options(
            working_copies="always", working_copy_dir=ssd
        ),
        ExitStack() as held,
    ):
        assert working_copies.working_alignment(
            held, str(source), access="sequential-once", disk=[(str(ssd / "job"), GIB)]
        ) == str(source)
    assert list(archive.glob("*.bam")) == [source]
    assert not list(ssd.rglob("*.bam"))


def test_2082_reuse_holds_both_readers_then_expires(disks, monkeypatch):
    archive, ssd, *_ = disks
    source = _sample(archive)
    wall = time.time()
    with working_copies.working_copy_options(
        working_copy_dir=ssd, working_copies="always"
    ):
        with ExitStack() as first, ExitStack() as second:
            copy = Path(
                working_copies.working_alignment(first, str(source), access="sampled")
            )
            assert copy.is_relative_to(ssd)
            with working_copies.working_copy_options(
                working_copy_dir=ssd, working_copies="auto"
            ):
                assert working_copies.working_alignment(
                    second, str(source), access="multi-pass"
                ) == str(copy)
                assert working_copies.working_alignment(
                    second, str(source), access="sampled"
                ) == str(source)
            (cache,) = working_copies.working_copy_caches()
            (entry,) = cache.inventory()
            first.close()
            monkeypatch.setattr(time, "time", lambda: wall + 25 * 3600)
            assert cache.remove(entry.id) == "busy"
            assert cache.inventory()[0].in_use
            assert copy.is_file()
        assert cache.inventory() == []
        assert not copy.exists()
    assert source.is_file()


def test_2082_changed_index_and_size_cap_evict_oldest_idle(disks):
    archive, ssd, *_ = disks
    sources = [_sample(archive, str(i)) for i in range(3)]
    size = sources[0].stat().st_size + sources[0].with_suffix(".bai").stat().st_size
    distinct: list[Path] = []
    with working_copies.working_copy_options(
        working_copy_dir=ssd,
        working_copies="always",
        working_copy_max_size=(2 * size + 8) / GIB,
    ):
        for sample in sources[:2]:
            with ExitStack() as held:
                distinct.append(
                    Path(
                        working_copies.working_alignment(
                            held, str(sample), access="sampled"
                        )
                    )
                )
            (cache,) = working_copies.working_copy_caches()
            used = next(
                item for item in cache.inventory() if item.source == str(sample)
            )
            if sample == sources[0]:
                # Set a distinct use time, including on filesystems with coarse timestamps.
                metadata = distinct[0].parents[1] / "bundle.json"
                os.utime(metadata, (used.last_used - 60, used.last_used - 60))
        with ExitStack() as held:
            assert Path(
                working_copies.working_alignment(
                    held, str(sources[2]), access="sampled"
                )
            ).is_relative_to(ssd)
        assert not distinct[0].exists()
        assert distinct[1].exists()
        sources[1].with_suffix(".bai").write_bytes(b"new index")
        with (
            working_copies.working_copy_options(
                working_copy_dir=ssd, working_copies="auto"
            ),
            ExitStack() as held,
        ):
            assert working_copies.working_alignment(
                held, str(sources[1]), access="concurrent-regions"
            ) == str(sources[1])
        assert not distinct[1].exists()
        with ExitStack() as held:
            changed = Path(
                working_copies.working_alignment(
                    held, str(sources[1]), access="sampled"
                )
            )
            assert changed.is_relative_to(ssd)
            assert changed.with_suffix(".bai").read_bytes() == b"new index"


@pytest.mark.parametrize("limit", ["cap", "free-space"])
def test_2082_refused_bundle_does_not_evict_a_usable_copy(disks, limit):
    archive, ssd, volumes, _ = disks
    kept = _sample(archive, "kept")
    refused = _sample(archive, "refused")
    refused.write_bytes(b"large" * 1000)
    with working_copies.working_copy_options(
        working_copy_dir=ssd,
        working_copies="always",
        working_copy_max_size=1024 / GIB if limit == "cap" else None,
    ):
        with ExitStack() as held:
            copy = Path(
                working_copies.working_alignment(held, str(kept), access="sampled")
            )
        assert copy.is_relative_to(ssd)
        if limit == "free-space":
            volumes.free[ssd] = 128 / GIB
        with ExitStack() as held:
            assert working_copies.working_alignment(
                held, str(refused), access="sampled"
            ) == str(refused)
        assert copy.read_bytes() == kept.read_bytes()


@pytest.mark.parametrize("separate_roots", [False, True])
def test_2116_reads_and_reference_share_one_job_disk_reserve(disks, separate_roots):
    archive, ssd, volumes, _ = disks
    source = _sample(archive)
    other = _sample(archive, "other")
    fasta = archive / "reference.fa"
    fasta.write_text(">chr1\nACGT\n", encoding="utf-8")
    Path(f"{fasta}.fai").write_text("chr1\t4\t6\t4\t5\n", encoding="utf-8")
    volumes.free[ssd] = 1.25
    disk = [(str(ssd / "job-output"), 3 * GIB // 4)]
    with (
        working_copies.working_copy_options(
            working_copy_dir=ssd, working_copies="always"
        ),
        ExitStack() as job,
        ExitStack() as other_job,
    ):
        assert Path(
            working_copies.working_alignment(
                job, str(source), access="sampled", disk=disk
            )
        ).is_relative_to(ssd)
        ref_root = ssd / "reference-cache" if separate_roots else ssd
        with working_copies.working_copy_options(
            working_copy_dir=ref_root, working_copies="always"
        ):
            selected = working_copies.working_path(
                job, str(fasta), "fasta", access="sampled", disk=disk
            )
        assert Path(selected).is_relative_to(ref_root)
        assert working_copies.working_alignment(
            other_job, str(other), access="sampled", disk=disk
        ) == str(other)


@pytest.mark.parametrize("layout", ["native", "windows-shared", "windows-distinct"])
def test_2116_jobs_in_distinct_roots_share_only_their_volume(
    disks, monkeypatch, layout
):
    archive, ssd, volumes, _ = disks
    data, other = _sample(archive), _sample(archive, "other")
    root_a, root_b = ssd / "rootA", ssd / "rootB"
    root_a.mkdir()
    root_b.mkdir()
    volumes.free[ssd] = 1.25
    if layout.startswith("windows"):
        monkeypatch.setattr(working_copies, "sys", SimpleNamespace(platform="win32"))
        del volumes.free[ssd]
        volumes.free.update({root_a: 1.25, root_b: 1.25})
        volumes.devices.update(
            {root_a: 0x7A1B2C3D, root_b: 0x7A1B2C3D + (layout == "windows-distinct")}
        )
    config_a = _config(root_a, root_a, "always")
    config_b = _config(root_b, root_a, "always")
    disk = [(str(root_a / "out"), 3 * GIB // 4)]
    if layout == "windows-distinct":
        disk.append((str(root_b / "out"), 3 * GIB // 4))

    with ExitStack() as first, ExitStack() as second:
        with scoped_config(config_a):
            pinned = Path(
                working_copies.working_alignment(
                    first, str(data), access="sampled", disk=disk
                )
            )
        with (
            scoped_config(config_b),
            working_copies.working_copy_options(working_copy_dir=root_b),
        ):
            selected = Path(
                working_copies.working_alignment(
                    second, str(other), access="sampled", disk=disk
                )
            )
            if layout == "windows-distinct":
                assert selected.is_relative_to(root_b)
            else:
                assert selected == other
                first.close()
                selected = Path(
                    working_copies.working_alignment(
                        second, str(other), access="sampled", disk=disk
                    )
                )
                assert selected.is_relative_to(root_b)
        assert pinned.is_relative_to(root_a) and pinned.is_file()


def _mount_line(number: int, target: Path, fs: str, source: str) -> str:
    mount = target.resolve().as_posix().replace(" ", r"\040")
    source = source.replace(" ", r"\040")
    return f"{number} 1 0:{number} /@ {mount} rw - {fs} {source} rw\n"


@pytest.mark.skipif(os.name == "nt", reason="Linux mount table uses POSIX paths")
@pytest.mark.parametrize(
    "layout", ["btrfs", "btrfs-source", "zfs", "distinct-zfs", "malformed"]
)
def test_2116_linux_shared_pools_count_other_subvolumes(disks, monkeypatch, layout):
    from wgsextract_cli.core import working_copy_space

    archive, ssd, volumes, _ = disks
    data, other = _sample(archive), _sample(archive, "other")
    root_a, root_b = ssd / "root A", ssd / "rootB"
    root_a.mkdir()
    root_b.mkdir()
    del volumes.free[ssd]
    volumes.free.update({root_a: 1.25, root_b: 1.25})
    monkeypatch.setattr(working_copy_space, "sys", SimpleNamespace(platform="linux"))

    if layout.startswith("btrfs"):
        disk_a, disk_b = ssd / "block A", ssd / "block-b"
        sysfs = ssd / "sysfs"
        if layout == "btrfs":
            devices = sysfs / "11111111-2222-4333-a444-555555555555" / "devices"
            for block in (disk_a, disk_b):
                (devices / block.name).mkdir(parents=True)
        else:
            disk_b = disk_a
        iterdir = Path.iterdir
        monkeypatch.setattr(
            Path,
            "iterdir",
            lambda path: iterdir(sysfs if path == Path("/sys/fs/btrfs") else path),
        )
        table = _mount_line(10, root_a, "btrfs", str(disk_a)) + _mount_line(
            11, root_b, "btrfs", str(disk_b)
        )
    else:
        second_pool = "tank.guard" if layout == "distinct-zfs" else "tank"
        table = _mount_line(10, root_a, "zfs", "tank/a")
        if layout == "malformed":
            table += _mount_line(12, ssd / "scratch", "tmpfs", "")
            table += "not a mountinfo record\n"
        table += _mount_line(11, root_b, "zfs", f"{second_pool}/b")
    fake_mountinfo(monkeypatch, table)

    def acquire(stack, base, source, output):
        with working_copies.working_copy_options(
            working_copy_dir=base, working_copies="always"
        ):
            return Path(
                working_copies.working_alignment(
                    stack,
                    str(source),
                    access="sampled",
                    disk=[(str(output / "out"), 3 * GIB // 4)],
                )
            )

    with ExitStack() as first, ExitStack() as second:
        shared = layout != "distinct-zfs"
        assert acquire(
            first, root_a, data, root_b if shared else root_a
        ).is_relative_to(root_a)
        selected = acquire(second, root_b, other, root_a if shared else root_b)
        if shared:
            assert selected == other
        else:
            assert selected.is_relative_to(root_b)


def test_2116_in_flight_copy_counts_before_writing_to_disk(disks):
    archive, ssd, volumes, _ = disks
    data, other = _sample(archive), _sample(archive, "other")
    bundle_size = data.stat().st_size + data.with_suffix(".bai").stat().st_size
    volumes.free[ssd] = 1.5 * bundle_size / GIB
    during_copy = []

    def try_other_cache(event):
        if event.stage != "working_copy" or during_copy:
            return
        with (
            execution_context.bound(progress=None),
            working_copies.working_copy_options(
                working_copy_dir=ssd / "rootB", working_copies="always"
            ),
            ExitStack() as second,
        ):
            during_copy.append(
                working_copies.working_alignment(second, str(other), access="sampled")
            )

    with (
        execution_context.bound(progress=try_other_cache),
        working_copies.working_copy_options(
            working_copy_dir=ssd / "rootA", working_copies="always"
        ),
        ExitStack() as first,
    ):
        assert Path(
            working_copies.working_alignment(first, str(data), access="sampled")
        ).is_relative_to(ssd / "rootA")
    assert during_copy == [str(other)]
    assert not list((ssd / "rootB").rglob(other.name))


@pytest.mark.parametrize("layout", ["same-device", "different", "same-btrfs"])
def test_2116_fallback_cache_does_not_bypass_a_pool_space_refusal(
    disks, tmp_path, monkeypatch, layout
):
    archive, ssd, volumes, speeds = disks
    data = _sample(archive)
    other = _sample(archive, "other")
    cache_base = ssd / "scratch"
    fallback = ssd if layout == "same-device" else tmp_path / "second-ssd"
    if layout != "same-device":
        fallback.mkdir()
        volumes.free[fallback] = 100
        speeds[fallback] = "fast"
    volumes.free[ssd] = 1.25
    cap = ""
    disk = [(str(ssd / "job-output"), 3 * GIB // 4)]
    if layout == "same-btrfs":
        from wgsextract_cli.core import working_copy_space

        if os.name == "nt":
            pytest.skip("Linux mount table uses POSIX paths")
        monkeypatch.setattr(
            working_copy_space, "sys", SimpleNamespace(platform="linux")
        )
        dev = str(tmp_path / "block")
        fake_mountinfo(
            monkeypatch,
            _mount_line(10, ssd, "btrfs", dev)
            + _mount_line(11, fallback, "btrfs", dev),
        )
        # A local cap would allow the copy in the empty fallback cache.
        size = data.stat().st_size + data.with_suffix(".bai").stat().st_size
        cap = f"working_copy_max_size = {size / GIB}\n"
        disk = []
    config = tmp_path / "roots.toml"
    config.write_text(
        f'temp_directory = "{cache_base.as_posix()}"\n'
        f'state_directory = "{(fallback / "state").as_posix()}"\n'
        '[storage]\nworking_copies = "always"\n' + cap,
        encoding="utf-8",
    )
    with scoped_config(config), ExitStack() as first, ExitStack() as second:
        pinned = Path(
            working_copies.working_alignment(
                first, str(data), access="sampled", disk=disk
            )
        )
        assert pinned.is_relative_to(cache_base)
        selected = Path(
            working_copies.working_alignment(
                second, str(other), access="sampled", disk=disk
            )
        )
        if layout == "different":
            assert selected.is_relative_to(fallback)
        else:
            assert selected == other
        assert pinned.is_file()


@pytest.mark.parametrize("interrupt", ["cancel", "source-changed"])
def test_2082_failed_copy_is_not_published(disks, interrupt):
    archive, ssd, *_ = disks
    source = _sample(archive)
    token = CancelToken()

    def react(event):
        if event.stage != "working_copy":
            return
        if interrupt == "cancel":
            token.cancel()
        else:
            source.write_bytes(b"changed")

    with (
        working_copies.working_copy_options(
            working_copy_dir=ssd, working_copies="always"
        ),
        execution_context.bound(cancel=token, progress=react),
        ExitStack() as held,
    ):
        if interrupt == "cancel":
            with pytest.raises(Cancelled):
                working_copies.working_alignment(held, str(source), access="sampled")
        else:
            assert working_copies.working_alignment(
                held, str(source), access="sampled"
            ) == str(source)
        (cache,) = working_copies.working_copy_caches()
        assert cache.inventory() == []
        assert not list(ssd.rglob("*.partial"))
    assert source.is_file()


def test_2116_crash_reclaims_partial_and_dead_reader_across_roots(disks):
    archive, ssd, volumes, _ = disks
    source = _sample(archive)
    other = _sample(archive, "other")
    root_a, root_b = ssd / "rootA", ssd / "rootB"
    volumes.free[ssd] = 1.25
    reservation = 3 * GIB // 4
    disk = [(str(ssd / "out"), reservation)]
    script = """
import os, sys
from contextlib import ExitStack
from pathlib import Path
from pytest import MonkeyPatch
from tests.disk_volumes import Volumes, fake_mountinfo
from wgsextract_cli.core.execution_context import bound
from wgsextract_cli.core.settings_schema import StorageSettings
from wgsextract_cli.core.working_copies import WorkingCopyCache
source, root = map(Path, sys.argv[1:3])
patch = MonkeyPatch()
Volumes(patch).free.update({source.parent: 100, root.parent: 1.25})
fake_mountinfo(patch)
def progress(event):
    if sys.argv[3] == "partial" and event.stage == "working_copy":
        os._exit(5)
with bound(progress=progress), ExitStack() as stack:
    assert WorkingCopyCache(root, StorageSettings(working_copies="always")).acquire(
        stack, (source, source.with_suffix(".bai")), int(sys.argv[4]), allow_create=True
    )
    os._exit(5)
"""
    with working_copies.working_copy_options(working_copy_dir=root_a):
        for phase in ("partial", "reader"):
            result = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    script,
                    str(source),
                    str(root_a),
                    phase,
                    str(reservation),
                ],
                timeout=20,
                check=False,
            )
            assert result.returncode == 5
            with (
                working_copies.working_copy_options(
                    working_copy_dir=root_b, working_copies="always"
                ),
                ExitStack() as held,
            ):
                assert Path(
                    working_copies.working_alignment(
                        held, str(other), access="sampled", disk=disk
                    )
                ).is_relative_to(root_b)
            assert not list(root_a.rglob("*.partial"))
            (cache,) = working_copies.working_copy_caches()
            entries = cache.inventory()
            if phase == "partial":
                assert entries == []
            else:
                (entry,) = entries
                assert not entry.in_use
                assert cache.remove(entry.id) == "removed"
    assert source.is_file()


@needs_htslib
def test_2082_cli_override_and_library_keep_original_cram_and_fasta(
    disks, tmp_path, capsys
):
    archive, ssd, *_ = disks
    sample = snp_sample(archive)
    config = _config(tmp_path, tmp_path / "unused", "never")
    with config.open("a", encoding="utf-8") as settings:
        settings.write("working_copy_max_size = 0\nworking_copy_idle_hours = 0\n")
    dictionary = Path(sample.ref).with_suffix(".dict")
    dictionary.write_text("@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:3000\n", encoding="utf-8")
    out = tmp_path / "calls"
    source_hash = fingerprint(sample.cram)
    with scoped_config(config):
        created = library.add(library.LibraryAddParams(paths=(Path(sample.cram),)))
        entry = created.details["changed"][0]["id"]
        capsys.readouterr()
        main(
            [
                "call",
                "small",
                "--config",
                str(config),
                "--input",
                sample.cram,
                "--ref",
                sample.ref,
                "--outdir",
                str(out),
                "--region",
                "chr1:700-1800",
                "--threads",
                "1",
                "--ploidy",
                "2",
                "--reference-evidence",
                "gvcf",
                "--working-copies",
                "always",
                "--working-copy-dir",
                str(ssd),
                "--working-copy-max-size",
                "1",
                "--working-copy-idle-hours",
                "24",
                "--json",
            ]
        )
    manifest = json.loads(capsys.readouterr().out)
    assert manifest["status"] == "ok"
    assert (
        next(item for item in manifest["inputs"] if item["path"] == sample.cram)[
            "fingerprint"
        ]
        == source_hash
    )
    assert ".wgse-working-copies" not in json.dumps(manifest)
    called = out / f"{Path(sample.cram).stem}_snp.vcf.gz"
    assert vcf_calls(called) == sample.calls
    for output_vcf in (called, out / f"{Path(sample.cram).stem}_snp.indel.g.vcf.gz"):
        header = "\n".join(_vcf_header_lines(output_vcf))
        assert sample.ref in header and ".wgse-working-copies" not in header
    variant = next(item for item in manifest["outputs"] if item["path"] == str(called))
    assert variant["artifact"]["called_from"][0]["path"] == sample.cram
    cache_files = {item.name for item in ssd.rglob("*") if item.is_file()}
    assert {"s.cram", "s.cram.crai", "ref.fa", "ref.fa.fai", "ref.dict"} <= cache_files
    with scoped_config(config):
        shown = library.show(library.LibraryShowParams(entry=entry))
    files = {item["path"]: item["origin"] for item in shown.details["file_list"]}
    assert files[sample.cram] == "lab"
    assert files[str(called)] == "generated"


@needs_htslib
def test_2082_scoped_server_plans_intervals_and_gvcf_with_original_reference(
    disks, tmp_path
):
    archive, ssd, *_ = disks
    contig = "HLA-A*01:01:01:01"
    sample = snp_bam_sample(archive, contig=contig)
    out = tmp_path / "calls"
    out.mkdir()
    ploidy = archive / "ploidy.txt"
    ploidy.write_text(f"{contig}\t1300\t1400\t*\t0\n*\t*\t*\t*\t2\n", encoding="utf-8")
    # Give the real server worker two volumes without needing two physical disks.
    worker = """
import sys
from pathlib import Path
from pytest import MonkeyPatch
from tests.disk_volumes import Volumes, fake_mountinfo
from wgsextract_cli.core import working_copies
from wgsextract_cli.server.worker import main

archive, ssd = map(Path, sys.argv[1:])
with MonkeyPatch.context() as patch:
    Volumes(patch).free.update({archive: 100, ssd: 100})
    fake_mountinfo(patch)
    patch.setattr(working_copies, "drive_speed", lambda path: "fast" if path.is_relative_to(ssd) else "unknown")
    raise SystemExit(main())
"""
    worker_req = json.dumps(
        {
            "op": "call/small",
            "params": {
                "input": sample.bam,
                "ref": sample.ref,
                "outdir": str(out),
                "region": f"{{{contig}}}:900-1700",
                "threads": 1,
                "ploidy_file": str(ploidy),
                "reference_evidence": "gvcf",
            },
            "config": str(_config(tmp_path, ssd, "always")),
            "allowed": [str(archive), str(out)],
        }
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", worker, str(archive), str(ssd)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        assert (
            proc.stdin is not None
            and proc.stdout is not None
            and proc.stderr is not None
        )
        proc.stdin.write(worker_req + "\n")
        proc.stdin.flush()
        stdout_lines = list(proc.stdout)
        proc.stdin.close()
        stderr_text = proc.stderr.read()
        rc = proc.wait(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
    assert rc == 0, stderr_text
    messages = [json.loads(line) for line in stdout_lines if line.strip()]
    result_msg = next(msg for msg in messages if msg.get("event") == "result")
    assert list(ssd.rglob(Path(sample.ref).name))
    assert vcf_calls(out / f"{Path(sample.bam).stem}_snp.vcf.gz") == sample.calls
    gvcf = next(
        output
        for output in result_msg["result"]["outputs"]
        if output["role"] == "reference_evidence"
    )
    assert gvcf["metrics"]["ploidy_zero"] == f"{contig}:1300-1400"
    assert Path(gvcf["path"]).is_file()
    # #2083: worker reports path-free working-copy usage in progress events.
    expected_size = sum(path.stat().st_size for path in ssd.glob("*/**/data/*"))
    assert expected_size > Path(sample.bam).stat().st_size
    progress_msgs = [msg for msg in messages if msg.get("event") == "progress"]
    assert progress_msgs[-1]["stage"] == "finish"
    wc_usages = [
        msg["working_copy"] for msg in progress_msgs if msg.get("working_copy")
    ]
    assert wc_usages and wc_usages[-1] == {"bytes": expected_size, "idle_hours": 24}
    assert ".wgse-working-copies" not in json.dumps(wc_usages[-1])


@needs_htslib
@pytest.mark.parametrize("kind", ["bam", "cram"])
@pytest.mark.parametrize("male", [False, True])
def test_2082_bcftools_path_sample_keeps_original_name_and_ploidy(
    disks, tmp_path, kind, male
):
    archive, ssd, *_ = disks
    made = (
        snp_bam_sample(archive, read_group="@RG\tID:rg", contig="chrX")
        if kind == "bam"
        else snp_sample(archive, read_group="@RG\tID:rg", contig="chrX")
    )
    reads = Path(getattr(made, kind))
    out = tmp_path / "calls"
    ploidy_file = tmp_path / "ploidy.txt"
    ploidy_file.write_text(
        "chrX\t1\t3000\tM\t1\nchrX\t1\t3000\tF\t2\n", encoding="utf-8"
    )
    with scoped_config(_config(tmp_path, ssd, "always")):
        if male:
            sample_api.facts_set(
                sample_api.LibraryFactsSetParams(input=reads, sex="Male")
            )
        result = call_api.small(
            call_api.CallSmallParams(
                input=reads,
                ref=Path(made.ref),
                outdir=out,
                region="chrX:700-1800",
                threads=1,
                ploidy=None if male else "2",
                ploidy_file=ploidy_file if male else None,
                reference_evidence="gvcf",
            )
        )
    assert result.status == "ok"
    assert list(ssd.rglob(Path(made.ref).name))
    assert not list(ssd.rglob(reads.name))
    for output in (
        out / f"{reads.stem}_snp.vcf.gz",
        out / f"{reads.stem}_snp.indel.g.vcf.gz",
    ):
        assert _vcf_samples(output) == [str(reads)]
        (call,) = vcf_calls(output, "chrX:1000")
        assert call[1] == "1000" and call[-1] == ("1" if male else "1/1")


@needs_htslib
@pytest.mark.parametrize(
    ("region", "copies"),
    [
        ("chr1", True),
        ("chr1:1-2999", False),
        ("chr1:700-1149,chr1:700-1149,chr1:700-1149", False),
    ],
)
def test_2082_serial_snp_and_indel_calls_use_the_planned_region_scope(
    disks, tmp_path, region, copies
):
    archive, ssd, *_ = disks
    sample = snp_bam_sample(archive)
    with scoped_config(_config(tmp_path, ssd)):
        result = call_api.all(
            call_api.CallAllParams(
                input=Path(sample.bam),
                ref=Path(sample.ref),
                outdir=tmp_path / "calls",
                threads=1,
                ploidy="2",
                types="snp,indel",
                region=region,
            )
        )
    assert result.exit_code == 0
    assert bool(list(ssd.rglob(Path(sample.bam).name))) is copies


@needs_htslib
@pytest.mark.parametrize("operation", ["sampled", "regional", "streaming"])
def test_2082_single_read_plans_do_not_create_cold_copies(disks, tmp_path, operation):
    archive, ssd, *_ = disks
    sample = snp_bam_sample(archive)
    with scoped_config(_config(tmp_path, ssd)):
        if operation == "sampled":
            results = qc.coverage(
                qc.QcCoverageParams(
                    input=Path(sample.bam),
                    outdir=tmp_path / "coverage",
                    region="chr1",
                    quick=True,
                )
            )
        else:
            results = qc.coverage(
                qc.QcCoverageParams(
                    input=Path(sample.bam),
                    outdir=tmp_path / "coverage",
                    region="chr1:700-1800" if operation == "regional" else None,
                )
            )
    assert results.exit_code == 0
    assert not list(ssd.iterdir())


@needs_tools("samtools", "minimap2")
def test_2082_chunked_realign_reads_copy_without_changing_original_lineage(
    disks, tmp_path, ont
):
    import shutil

    archive, ssd, *_ = disks
    cram = archive / "reads.cram"
    shutil.copyfile(ont["cram"], cram)
    shutil.copyfile(ont["cram"] + ".crai", Path(f"{cram}.crai"))
    params = reads.ReadsRealignParams(
        input=cram,
        ref=Path(ont["ref"]),
        outdir=tmp_path / "aligned",
        platform="ont",
        aligner="minimap2",
        threads=2,
        memory="256M",
        chunk_size=str(cram.stat().st_size // 8),
    )
    with scoped_config(_config(tmp_path, ssd, "always")):
        result = reads.realign(params)
    alignment = next(output for output in result.outputs if output.role == "alignment")
    assert str(cram) in {record.path for record in result.inputs}
    assert ".wgse-working-copies" not in json.dumps(result.to_dict())
    assert list(ssd.rglob(cram.name))
    run_command(["samtools", "quickcheck", alignment.path])


def test_2082_server_lists_and_removes_only_allowed_idle_copies(disks, tmp_path):
    archive, ssd, *_ = disks
    original = _sample(archive)
    private = archive / "not-allowed"
    private.mkdir()
    hidden = _sample(private, "other")
    visible = archive / "allowed"
    visible.mkdir()
    for path in (original, original.with_suffix(".bai")):
        path.rename(visible / path.name)
    original = visible / original.name
    with (
        scoped_config(_config(tmp_path, ssd, "always")),
        _serve(tmp_path, [visible], in_process=True) as client,
    ):
        with ExitStack() as held:
            for path in (original, hidden):
                assert Path(
                    working_copies.working_alignment(held, str(path), access="sampled")
                ).is_relative_to(ssd)
            assert client.request("GET", "/working-copies", token=None)[0] == 401
            status, inventory = client.request("GET", "/working-copies")
            assert status == 200
            validate(inventory, "WorkingCopies")
            (copy,) = inventory["copies"]
            assert copy["source"] == str(original) and copy["in_use"]
            route = f"/working-copies/{copy['id']}"
            assert client.request("DELETE", route)[0] == 409
            assert client.request("DELETE", f"/working-copies/{'0' * 64}")[0] == 404
        status, removal = client.request("DELETE", route)
        assert (status, removal) == (200, {"removed": True})
        validate(removal, "WorkingCopyRemoved")
        assert client.request("GET", "/working-copies")[1]["copies"] == []
    assert original.is_file() and hidden.is_file()


@needs_tools("samtools")
def test_2082_serve_explicit_cache_flags_reach_workers_and_janitor(disks, tmp_path):
    archive, ssd, *_ = disks
    reads = snp_bam_sample(archive).bam
    out = tmp_path / "coverage"
    out.mkdir()
    configured, override = ssd / "configured", ssd / "override"
    config = _config(tmp_path, configured, "always")

    def seed(name: str, folder: Path, *, stale: bool = False) -> Path:
        source = _sample(archive, name)
        with (
            working_copies.working_copy_options(
                working_copies="always", working_copy_dir=folder
            ),
            ExitStack() as held,
        ):
            copy = Path(
                working_copies.working_alignment(held, str(source), access="sampled")
            )
        assert copy.is_relative_to(folder)
        if stale:
            two_hours_ago = time.time() - 7200
            os.utime(copy.parents[1] / "bundle.json", (two_hours_ago, two_hours_ago))
        return copy

    untouched = seed("configured", configured, stale=True)
    expired = seed("expired", override, stale=True)
    fresh = seed("fresh", override)
    # Install only the OS volume fake in both the CLI process and its workers.
    startup = tmp_path / "startup"
    startup.mkdir()
    (startup / "sitecustomize.py").write_text(
        f"""
from pathlib import Path
from pytest import MonkeyPatch
from tests.disk_volumes import Volumes, fake_mountinfo
from wgsextract_cli.core import working_copies
archive, ssd = Path({str(archive)!r}), Path({str(ssd)!r})
patch = MonkeyPatch()
Volumes(patch).free.update({{archive: 100, ssd: 100}})
fake_mountinfo(patch)
patch.setattr(working_copies, "drive_speed", lambda path: "fast" if path.is_relative_to(ssd) else "unknown")
""",
        encoding="utf-8",
    )
    daemon_bin = ensure_wgsextractd_binary()
    env = {
        **os.environ,
        "PATH": os.pathsep.join(
            filter(None, (str(daemon_bin.parent), os.environ.get("PATH")))
        ),
        "PYTHONPATH": os.pathsep.join(
            filter(
                None,
                (
                    str(startup),
                    str(Path(__file__).resolve().parents[1]),
                    os.getenv("PYTHONPATH"),
                ),
            )
        ),
    }
    discovery = tmp_path / "state" / "server" / "server.json"
    with (
        (tmp_path / "serve.log").open("w", encoding="utf-8") as log,
        subprocess.Popen(
            [
                sys.executable,
                "-m",
                "wgsextract_cli",
                "serve",
                "--config",
                str(config),
                "--port",
                "0",
                "--allow",
                str(archive),
                "--allow",
                str(out),
                "--working-copies",
                "never",
                "--working-copy-dir",
                str(override),
                "--working-copy-max-size",
                "8",
                "--working-copy-idle-hours",
                "1",
            ],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=log,
        ) as server,
    ):
        try:
            deadline = time.monotonic() + 30
            while not discovery.is_file() or expired.exists():
                assert server.poll() is None, "serve exited before cache maintenance"
                assert time.monotonic() < deadline, (
                    "serve did not prune the overridden cache"
                )
                time.sleep(0.05)
            assert untouched.is_file()
            address = json.loads(discovery.read_text(encoding="utf-8"))
            client = Client(address["url"].removesuffix("/v1"))
            auth = {"token": address["token"]}
            status, inventory = client.request("GET", "/working-copies", **auth)
            assert status == 200
            assert (
                inventory["mode"],
                inventory["max_size_gib"],
                inventory["idle_hours"],
            ) == ("never", 8, 1)
            (entry,) = inventory["copies"]
            assert Path(entry["source"]).name == fresh.name

            status, job = client.request(
                "POST",
                "/ops/qc/coverage?wait=30",
                {"input": reads, "outdir": str(out), "region": "chr1:700-1800"},
                **auth,
            )
            assert status == 200 and job["status"] == "succeeded", job
            assert "working_copy" not in job
            assert not list(ssd.rglob(Path(reads).name))
            assert client.request(
                "DELETE", f"/working-copies/{entry['id']}", **auth
            ) == (200, {"removed": True})
            assert not fresh.exists()
        finally:
            if server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    server.kill()


def test_2082_cache_callers_declare_access_pattern():
    root = Path(__file__).resolve().parents[1] / "src/wgsextract_cli"
    cache_module = "wgsextract_cli.core.working_copies"
    entry_points = {"working_alignment", "working_cram_reference", "working_path"}
    undeclared = []
    for source in root.rglob("*.py"):
        text = source.read_text(encoding="utf-8")
        if "working_copies" not in text:
            continue
        calls = list(ast.walk(ast.parse(text)))
        names = {
            entry.asname or entry.name
            for node in calls
            if isinstance(node, ast.ImportFrom) and node.module == cache_module
            for entry in node.names
            if entry.name in entry_points
        }
        for node in calls:
            if not isinstance(node, ast.Call):
                continue
            target = node.func
            invokes_cache = (isinstance(target, ast.Name) and target.id in names) or (
                isinstance(target, ast.Attribute) and target.attr in entry_points
            )
            if invokes_cache and not any(arg.arg == "access" for arg in node.keywords):
                undeclared.append((source.relative_to(root), node.lineno))
    assert not undeclared


@pytest.mark.parametrize(
    ("platform", "output", "expected"),
    [
        ("linux", b"disk 0 0 usb\n", "slow"),
        ("linux", b"crypt 0 0 \npart 0 0 nvme\ndisk 0 0 nvme\n", "fast"),
        ("darwin", plistlib.dumps({"SolidState": True}), "fast"),
        ("win32", b'{"bus":"USB","media":"SSD"}', "slow"),
        ("win32", b'{"bus":"SATA","media":"SSD"}', "fast"),
    ],
)
def test_2082_drive_type_reads_platform_volume(
    tmp_path, monkeypatch, platform, output, expected
):
    monkeypatch.setattr(drives, "find_runtime", lambda *_names: sys.executable)
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(Path, "drive", property(lambda _: "C:"))
    monkeypatch.setattr(storage_placement, "windows_remote_drive", lambda _: False)
    monkeypatch.setattr(drives, "_windows_volume_properties", lambda _: None)
    monkeypatch.setattr(
        drives,
        "command_bytes",
        lambda *argv: b"/dev/test ext4\n" if argv[0] == "findmnt" else output,
    )
    assert drives.drive_speed(tmp_path) == expected


@pytest.mark.parametrize(
    ("properties", "expected"),
    [
        ((7, False), "slow"),  # USB SSD
        ((17, None), "fast"),  # NVMe
        ((11, False), "fast"),  # SATA SSD
        ((11, True), "slow"),  # SATA hard disk
        ((11, None), "asked"),
        ((14, False), "asked"),  # virtual disk
        (None, "asked"),
    ],
)
def test_2297_windows_drive_type_starts_powershell_only_without_a_volume_answer(
    monkeypatch, properties, expected
):
    monkeypatch.setattr(drives, "_windows_volume_properties", lambda _: properties)
    monkeypatch.setattr(drives, "find_runtime", lambda *_names: "powershell")
    asked = []
    monkeypatch.setattr(drives, "command_bytes", lambda *argv: asked.append(argv))
    speed = drives._windows_speed(PureWindowsPath("D:/genomes"))
    assert ("asked" if asked else speed) == expected


@pytest.mark.skipif(sys.platform != "win32", reason="Windows volume query")
def test_2297_windows_volume_answers_for_its_own_drive(tmp_path):
    assert drives._windows_volume_properties(tmp_path.drive[0]) is not None


@pytest.mark.skipif(os.name == "nt", reason="Linux mount table uses POSIX paths")
def test_2082_network_mount_does_not_need_block_probe(tmp_path, monkeypatch):
    mount = tmp_path / "nfs"
    mount.mkdir()
    monkeypatch.setattr(sys, "platform", "linux")
    real_read = Path.read_text

    def mountinfo(path, *args, **kwargs):
        if str(path) == "/proc/self/mountinfo":
            return f"1 0 0:1 / {mount.as_posix()} rw - nfs server:/path rw\n"
        return real_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", mountinfo)
    assert drives.drive_speed(mount) == "slow"


def test_2082_cloud_sync_folder_is_not_a_confirmed_local_or_slow_volume(tmp_path):
    folder = tmp_path / "OneDrive"
    folder.mkdir()
    assert drives.drive_speed(folder) == "unknown"


def test_2606_config_args_honors_patched_working_copies_working_copy_args(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Patching working_copies.working_copy_args still intercepts config.config_args()."""
    from wgsextract_cli.core import config as core_config

    monkeypatch.setattr(
        working_copies, "working_copy_args", lambda: ["--working-copies", "never"]
    )
    args = core_config.config_args()
    assert "--working-copies" in args
    assert args[args.index("--working-copies") + 1] == "never"

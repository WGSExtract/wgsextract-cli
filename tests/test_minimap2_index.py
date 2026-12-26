"""Saved long-read indexes: publication, verification and mapping."""

import hashlib
import json
import mmap
import os
import random
import sys
from pathlib import Path

import pytest

from tests.htslib_helpers import needs_tools, write_fasta
from wgsextract_cli import api
from wgsextract_cli.api import RefIndexParams
from wgsextract_cli.core.errors import UsageError

pytestmark = [
    needs_tools("samtools", "minimap2"),
    pytest.mark.usefixtures("reference_memory_capacity"),
]


@pytest.fixture
def reference(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    rng = random.Random(2976)
    return write_fasta(
        tmp_path / "genome.fa",
        {
            name: "".join(rng.choices("ACGT", k=4000))
            for name in ("chr1", "chr1_alt", "decoy")
        },
    )


def build(ref, preset="map-ont"):
    api.ref.index(RefIndexParams(ref=ref, aligner="minimap2", preset=preset, threads=2))
    return Path(f"{ref}.{preset}.mmi")


@pytest.mark.parametrize(
    ("preset", "k", "w", "flags"),
    [("map-ont", 15, 10, 0), ("map-pb", 19, 10, 1), ("map-hifi", 19, 19, 0)],
)
def test_ref_index_single_part_metadata(reference, preset, k, w, flags):
    index = build(reference, preset)
    assert json.loads(Path(f"{index}.json").read_text(encoding="utf-8")) == {
        "schema": 1,
        "engine": "2.31-r1302",
        "preset": preset,
        "k": k,
        "w": w,
        "H": bool(flags),
        "flags": flags,
        "bucket_bits": 14,
        "I": 8_000_000_000,
        "parts": 1,
        "reference_sha256": hashlib.sha256(reference.read_bytes()).hexdigest(),
        "index_sha256": hashlib.sha256(index.read_bytes()).hexdigest(),
        "size": index.stat().st_size,
    }
    assert not Path(f"{reference}.bwt").exists()
    assert reference.with_suffix(".dict").is_file()
    before = index.stat()
    assert build(reference, preset).stat().st_mtime_ns == before.st_mtime_ns


def test_ref_index_requires_explicit_long_read_preset():
    with pytest.raises(UsageError, match="requires --preset"):
        RefIndexParams(aligner="minimap2")
    with pytest.raises(UsageError, match="only applies"):
        RefIndexParams(aligner="bwa", preset="map-pb")


def test_ref_index_reuses_verification_until_identity_changes(
    reference, monkeypatch, caplog
):
    from wgsextract_cli.core.alignment import minimap2_index as mmi

    index = build(reference)
    with monkeypatch.context() as patch:
        patch.setattr(mmi, "file_digest", pytest.fail)
        assert mmi.select_index(str(reference), "map-ont").path == index
    before = reference.stat()
    reference.write_bytes(reference.read_bytes().replace(b"A", b"T", 1))
    os.utime(reference, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert mmi.select_index(str(reference), "map-ont") is None
    assert "reference checksum" in caplog.text


@pytest.mark.parametrize(
    ("damage", "reason"),
    [
        ("truncate", "truncated"),
        ("append", "multi-part"),
        ("header", "parameters"),
        ("parts", "metadata"),
        ("payload", "index checksum"),
    ],
)
def test_ref_index_rejects_invalid_pair(reference, damage, reason, caplog):
    from wgsextract_cli.core.alignment import minimap2_index as mmi

    index = build(reference)
    manifest = Path(f"{index}.json")
    info = json.loads(manifest.read_text(encoding="utf-8"))
    data = bytearray(index.read_bytes())
    if damage == "append":
        data *= 2
    elif damage == "truncate":
        data.pop()
    elif damage == "header":
        data[8] ^= 1
    elif damage == "parts":
        info["parts"] = 2
    else:
        data[-1] ^= 1
    index.write_bytes(data)
    info["size"] = len(data)
    if damage != "payload":
        info["index_sha256"] = hashlib.sha256(data).hexdigest()
    manifest.write_text(json.dumps(info), encoding="utf-8")
    assert mmi.select_index(str(reference), "map-ont") is None
    assert reason in caplog.text


def test_ref_index_cancellation_cleans_private_output(reference, monkeypatch):
    from wgsextract_cli.core.alignment import minimap2_index as mmi
    from wgsextract_cli.core.operation_signals import Cancelled

    command = mmi.run_command

    def cancel_after_build(argv, **kwargs):
        result = command(argv, **kwargs)
        if "-d" in argv:
            raise Cancelled("Cancelled.")
        return result

    monkeypatch.setattr(mmi, "run_command", cancel_after_build)
    with pytest.raises(Cancelled):
        mmi.build_index(reference, "map-ont", 2)
    assert list(reference.parent.glob("*.mmi*")) == []


def test_ref_index_two_builders_publish_one_complete_pair(reference):
    from concurrent.futures import ThreadPoolExecutor

    from wgsextract_cli.core.alignment import minimap2_index as mmi

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(build, (reference, reference))
    assert first == second
    saved = mmi.select_index(str(reference), "map-ont")
    assert saved.index_sha256 == hashlib.sha256(first.read_bytes()).hexdigest()
    assert list(reference.parent.glob(".*.mmi-index-*")) == []


def test_ref_index_low_memory_reports_copy_option(reference, monkeypatch):
    from wgsextract_cli.core.alignment import memory

    monkeypatch.setattr(memory, "available_memory", lambda: 0)
    with pytest.raises(
        api.CommandFailed, match="about 13 GB of RAM once.*copy or download"
    ):
        build(reference)
    assert list(reference.parent.glob("*.mmi")) == []


def sam(path):
    from wgsextract_cli.core.utils import run_command

    lines = run_command(
        ["samtools", "view", "-h", "--no-PG", path], capture_output=True
    ).stdout.splitlines()
    return (
        [line for line in lines if not line.startswith("@PG")],
        [line for line in lines if line.startswith("@PG")],
    )


@pytest.mark.parametrize(
    ("platform", "preset", "canonical"),
    [
        ("ont", None, "map-ont"),
        ("clr", "subread", "map-pb"),
        ("hifi", "ccs", "map-hifi"),
    ],
)
def test_reads_align_saved_index_preserves_sam_and_resume(
    reference, tmp_path, platform, preset, canonical, monkeypatch
):
    from dataclasses import replace

    from wgsextract_cli.core.alignment import memory

    seq = reference.read_text(encoding="ascii").splitlines()[1]
    reads = tmp_path / "sample.fastq"
    reads.write_text(
        "".join(
            f"@read{i}\n{seq[p : p + 1500]}\n+\n{'I' * 1500}\n"
            for i, p in enumerate((700, 100, 700))
        ),
        encoding="ascii",
    )
    params = api.ReadsAlignParams(
        r1=reads,
        ref=reference,
        aligner="minimap2",
        platform=platform,
        preset=preset,
        outdir=tmp_path / "out",
        threads=1,
        memory="64M",
        native_aligners="off",
        format="BAM",
    )
    api.reads.align(params)
    output = tmp_path / "out" / "sample_aligned.bam"
    fresh, old = sam(output)
    assert [line.split("\t")[0] for line in fresh if not line.startswith("@")] == [
        "read1",
        "read0",
        "read2",
    ]
    index = build(reference, canonical)
    resumed = api.reads.align(params)
    assert resumed.metrics["steps_skipped"] == 2
    assert "minimap2_index" not in resumed.provenance.params
    assert sam(output) == (fresh, old)
    forced = replace(params, force_steps=("align",))
    monkeypatch.setattr(memory, "available_memory", lambda: 9 * 1024**3)
    plan = api.reads.align(replace(forced, dry_run=True))
    assert plan.details["minimap2_index"]["path"] == str(index)
    result = api.reads.align(forced)
    saved, programs = sam(output)
    assert saved == fresh
    assert str(index) not in "\n".join(old)
    assert f" {index} -" in "\n".join(programs)
    assert ("-K 10M" in "\n".join(programs)) == (platform == "ont")
    assert result.provenance.params["minimap2_index"] == plan.details["minimap2_index"]
    index.write_bytes(b"")
    resumed = api.reads.align(params)
    assert resumed.metrics["steps_skipped"] == 2
    assert resumed.provenance.params["minimap2_index"] == plan.details["minimap2_index"]
    assert sam(output) == (saved, programs)
    api.reads.align(forced)
    fallback, programs = sam(output)
    assert fallback == fresh
    assert f" {reference} -" in "\n".join(programs)
    assert "-K 10M" not in "\n".join(programs)


def test_index_engine_compatibility_includes_native_cuda(reference, caplog):
    from dataclasses import replace

    from wgsextract_cli.core.alignment.minimap2_index import select_index
    from wgsextract_cli.core.native_aligners import NativeAligner

    index = build(reference)
    native = NativeAligner(
        "minimap2",
        "wgse-minimap2",
        "wgse-minimap2",
        "wgse-minimap2",
        "0.4.1",
        "2.31-r1302",
        False,
        True,
        True,
    )
    assert select_index(str(reference), "map-ont", native).path == index
    assert (
        select_index(str(reference), "map-ont", replace(native, engine_version="2.32"))
        is None
    )
    assert "unverified minimap2 engine 2.32" in caplog.text


@pytest.mark.parametrize("enough", [True, False])
@pytest.mark.parametrize("late", [True, False])
def test_refused_index_rechecks_fresh_memory(
    reference, tmp_path, monkeypatch, enough, late
):
    from wgsextract_cli.commands.alignment import backends
    from wgsextract_cli.commands.reads import align

    index = build(reference)
    reads = tmp_path / "sample.fastq"
    seq = reference.read_text(encoding="ascii").splitlines()[1][:1500]
    reads.write_text(f"@one\n{seq}\n+\n{'I' * 1500}\n", encoding="ascii")
    params = api.ReadsAlignParams(
        r1=reads,
        ref=reference,
        aligner="minimap2",
        platform="ont",
        outdir=tmp_path / "out",
        threads=1,
        memory="64M",
        native_aligners="off",
        format="BAM",
    )
    run = align.align_minimap2

    def remove(job, **kwargs):
        index.unlink()
        run(job, **kwargs)

    if late:
        monkeypatch.setattr(align, "align_minimap2", remove)
    else:
        index.write_bytes(b"damaged")
    monkeypatch.setattr(backends, "available_memory", lambda: 16 << 30 if enough else 0)
    output = tmp_path / "out" / "sample_aligned.bam"
    if not enough:
        with pytest.raises(
            api.CommandFailed, match="Not enough memory.*copy or download"
        ):
            api.reads.align(params)
        assert not output.exists()
        return
    result = api.reads.align(params)
    assert "minimap2_index" not in result.provenance.params
    assert f" {reference} -" in "\n".join(sam(output)[1])


def test_copy_requires_full_verification_before_fast_reuse(
    reference, tmp_path, monkeypatch
):
    import shutil

    from wgsextract_cli.core.alignment import minimap2_index as mmi

    index = build(reference)
    target = tmp_path / "other.fa"
    for suffix in ("", ".fai", ".map-ont.mmi", ".map-ont.mmi.json"):
        shutil.copyfile(f"{reference}{suffix}", f"{target}{suffix}")
    copied = mmi.select_index(str(target), "map-ont")
    assert copied.index_sha256 == hashlib.sha256(index.read_bytes()).hexdigest()
    monkeypatch.setattr(mmi, "file_digest", pytest.fail)
    assert mmi.select_index(str(target), "map-ont") == copied


@pytest.mark.parametrize("action", ["remove", "replace", "process", "cancel"])
def test_genome_cleanup_preserves_unowned_indexes(reference, action):
    from wgsextract_cli.core.ref_library import processing, removal

    owned = build(reference)
    damaged = build(reference, "map-pb")
    damaged.write_bytes(b"not the published index")
    personal = Path(f"{reference}.map-hifi.mmi")
    personal.write_bytes(b"personal")
    if action == "remove":
        removal.remove_genome(reference.parent, reference.name)
    elif action == "replace":
        new = reference.with_name("replacement.fa")
        new.write_bytes(b">other\nAG\n")
        new.with_suffix(".dict").write_bytes(b"dict")
        processing._publish_genome_replacement(new, reference, None)
    elif action == "process":
        processing._remove_genome_indexes(str(reference))
    else:
        processing._remove_genome_files(str(reference))
    assert personal.read_bytes() == b"personal"
    assert damaged.read_bytes() == b"not the published index"
    assert Path(f"{damaged}.json").is_file()
    assert not owned.exists()
    assert not Path(f"{owned}.json").exists()


@pytest.mark.parametrize("metadata", [None, b"{}"])
def test_ref_index_never_overwrites_user_index(reference, metadata, caplog):
    from wgsextract_cli.core.alignment.minimap2_index import select_index

    index = Path(f"{reference}.map-ont.mmi")
    index.write_bytes(b"personal")
    if metadata is not None:
        Path(f"{index}.json").write_bytes(metadata)
    assert select_index(str(reference), "map-ont") is None
    if metadata is None:
        assert "missing metadata file" in caplog.text
    with pytest.raises(api.CommandFailed, match="Cannot verify ownership.*Move"):
        build(reference)
    assert index.read_bytes() == b"personal"


def test_ref_index_clears_abandoned_private_stage_before_space_check(
    reference, monkeypatch
):
    from wgsextract_cli.core.alignment import memory

    abandoned = reference.parent / f".{reference.name}.mmi-index-old"
    abandoned.mkdir()
    (abandoned / "index.mmi").write_bytes(b"interrupted")
    monkeypatch.setattr(memory, "available_memory", lambda: 0)
    with pytest.raises(api.CommandFailed, match="13 GB"):
        build(reference)
    assert not abandoned.exists()


@pytest.mark.parametrize(
    "change", ["same", "twice", "damaged", "reference", "low-memory", "one-shot"]
)
def test_streamed_index_changed_during_load_discards_attempt(
    reference, tmp_path, monkeypatch, change, caplog
):
    from wgsextract_cli.commands.alignment import backends, output

    index = build(reference)
    reads = tmp_path / "sample.fasta"
    reads.write_text(
        ">read\n" + reference.read_text(encoding="ascii").splitlines()[1][:1500] + "\n",
        encoding="ascii",
    )
    run = output.run_pipeline

    if change == "one-shot":
        monkeypatch.setattr(backends, "regular_files_bytes", lambda paths: None)
    attempts = []

    def mutate(stages, **kwargs):
        attempts.append(stages[0][-2])
        run(stages, **kwargs)
        if change == "twice" or len(attempts) == 1:
            if change == "reference":
                reference.write_bytes(b">other\nT\n")
            if change == "low-memory":
                monkeypatch.setattr(backends, "available_memory", lambda: 0)
            data = index.read_bytes()
            index.write_bytes(b"corrupt")
            if change in ("same", "twice"):
                index.write_bytes(data)
                os.utime(
                    index,
                    ns=(
                        index.stat().st_atime_ns,
                        index.stat().st_mtime_ns + 1000000000,
                    ),
                )

    monkeypatch.setattr(output, "run_pipeline", mutate)
    params = api.ReadsAlignParams(
        r1=reads,
        ref=reference,
        aligner="minimap2",
        platform="ont",
        outdir=tmp_path / "out",
        threads=1,
        memory="64M",
        native_aligners="off",
        format="BAM",
    )
    if change in ("same", "damaged"):
        api.reads.align(params)
        target = str(index if change == "same" else reference)
        assert attempts == [str(index), target]
        assert "Discarding" in caplog.text
        assert f" {target} {reads}" in "\n".join(
            sam(tmp_path / "out/sample_aligned.bam")[1]
        )
        return
    expected = {
        "one-shot": "cannot be replayed",
        "twice": "changed",
        "reference": "reference changed",
        "low-memory": "Not enough memory",
    }[change]
    with pytest.raises(api.CommandFailed, match=expected):
        api.reads.align(params)
    assert len(attempts) == (2 if change == "twice" else 1)
    assert not (tmp_path / "out/sample_aligned.bam").exists()
    assert not (tmp_path / "out/sample_aligned.bam.bai").exists()


@pytest.mark.parametrize("filesystem", ["exfat", "fuse.sshfs", "fuseblk"])
def test_same_identity_on_weak_mount_never_skips_checksum(
    reference, monkeypatch, filesystem
):
    import sys
    from pathlib import PurePosixPath

    from wgsextract_cli.core import storage_placement
    from wgsextract_cli.core.alignment import minimap2_index as mmi

    if sys.platform != "linux":
        pytest.skip("Linux mount types")
    monkeypatch.setattr(
        storage_placement,
        "linux_mounts",
        lambda: {PurePosixPath("/"): (filesystem, "/dev/volume")},
    )
    index = build(reference)
    saved = mmi.select_index(str(reference), "map-ont")
    key = mmi.digest_cache_key
    unchanged = key(index)
    monkeypatch.setattr(
        mmi, "digest_cache_key", lambda p: unchanged if p == index else key(p)
    )
    payload = bytearray(index.read_bytes())
    payload[-1] ^= 1
    index.write_bytes(payload)
    assert not saved.current(str(reference), force=True)
    assert mmi.select_index(str(reference), "map-ont") is None


@pytest.mark.parametrize("action", ["remove", "replace", "process", "cancel"])
def test_replaced_index_kept_after_ownership_check(
    reference, monkeypatch, action, caplog
):
    from wgsextract_cli.core.alignment import minimap2_index as mmi
    from wgsextract_cli.core.ref_library import processing, removal

    first = build(reference)
    second = build(reference, "map-pb")
    digest = mmi.file_digest

    def replace_earlier(path, *args):
        if path == second:
            tmp = first.with_name("user.mmi")
            tmp.write_bytes(b"user index")
            tmp.replace(first)
        return digest(path, *args)

    monkeypatch.setattr(mmi, "file_digest", replace_earlier)
    if action == "remove":
        removal.remove_genome(reference.parent, reference.name)
    elif action == "replace":
        other = reference.with_name("replacement.fa")
        other.write_bytes(b">other\nAG\n")
        other.with_suffix(".dict").write_bytes(b"dict")
        processing._publish_genome_replacement(other, reference, None)
    elif action == "process":
        processing._remove_genome_indexes(str(reference))
    else:
        processing._remove_genome_files(str(reference))
    assert first.read_bytes() == b"user index"
    assert Path(f"{first}.json").is_file()
    assert "changed after verification" in caplog.text
    assert not second.exists()


def test_removal_verifies_index_before_settings_lock(reference, monkeypatch):
    from wgsextract_cli.core.alignment import minimap2_index as mmi
    from wgsextract_cli.core.ref_library import removal

    index = build(reference)
    events = []
    digest = mmi.file_digest
    lock = removal.shared_file_lock

    def record_lock(*args, **kwargs):
        events.append("settings")
        return lock(*args, **kwargs)

    def record_digest(path, *args):
        if path == index:
            events.append("digest")
        return digest(path, *args)

    monkeypatch.setattr(removal, "shared_file_lock", record_lock)
    monkeypatch.setattr(mmi, "file_digest", record_digest)
    removal.remove_genome(reference.parent, reference.name)
    assert events == ["digest", "settings"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX private retirement")
@pytest.mark.parametrize("occupied", [True, False])
def test_retirement_restores_last_instant_swap_without_overwrite(
    reference, monkeypatch, occupied, caplog
):
    from wgsextract_cli.core.ref_library import index_retirement, removal

    index = build(reference)
    move = index_retirement.rename_noreplace

    def swap(source, dest):
        if source == index:
            new = index.with_name("new.mmi")
            new.write_bytes(b"new")
            new.replace(index)
            move(source, dest)
            if occupied:
                index.write_bytes(b"later")
        else:
            move(source, dest)

    monkeypatch.setattr(index_retirement, "rename_noreplace", swap)
    removal.remove_genome(reference.parent, reference.name)
    if occupied:
        assert index.read_bytes() == b"later"
        [preserved] = reference.parent.glob(".*.wgse-retiring-*")
        assert preserved.read_bytes() == b"new"
        assert str(preserved) in caplog.text
    else:
        assert index.read_bytes() == b"new"


def test_publish_no_hardlinks_uses_one_copy_and_json_first(reference, monkeypatch):
    import errno
    import shutil

    from wgsextract_cli.core.alignment import minimap2_index as mmi

    def unsupported(*args, **kwargs):
        raise OSError(errno.ENOTSUP, "no hard links")

    monkeypatch.setattr(os, "link", unsupported)
    monkeypatch.setattr(
        shutil,
        "copy2",
        lambda *args, **kwargs: pytest.fail("unexpected publication copy"),
    )
    index = build(reference)
    assert mmi.select_index(str(reference), "map-ont").path == index


def test_interrupted_mmi_publication_reuses_only_valid_orphan_metadata(reference):
    index = build(reference)
    index.unlink()
    assert build(reference).is_file()
    index.unlink()
    manifest = Path(f"{index}.json")
    manifest.write_bytes(b"personal")
    with pytest.raises(api.CommandFailed, match="Cannot verify ownership"):
        build(reference)
    assert manifest.read_bytes() == b"personal"


def test_publication_crash_leaves_only_retryable_json(reference, monkeypatch):
    from wgsextract_cli.core import atomic_output

    move = atomic_output.rename_noreplace
    index = Path(f"{reference}.map-ont.mmi")

    def crash(source, dest):
        if dest == index:
            raise OSError("simulated interruption")
        move(source, dest)

    with monkeypatch.context() as patch:
        patch.setattr(atomic_output, "rename_noreplace", crash)
        with pytest.raises(api.CommandFailed, match="simulated interruption"):
            build(reference)
    assert not index.exists()
    assert Path(f"{index}.json").is_file()
    assert build(reference) == index


def test_weak_mount_full_checks_once_per_run(reference, monkeypatch, caplog):
    from wgsextract_cli.core.alignment import minimap2_index as mmi

    index = build(reference)
    monkeypatch.setattr(mmi, "reliable_change_times", lambda paths: False)
    digest = mmi.file_digest
    checks = []

    def observed(path, *args):
        checks.append(path)
        return digest(path, *args)

    monkeypatch.setattr(mmi, "file_digest", observed)
    monkeypatch.setattr(mmi, "cached_file_sha256", lambda p, c, **_: observed(p, c)[0])
    with caplog.at_level("INFO"):
        for _ in range(2):
            saved = mmi.select_index(str(reference), "map-ont")
            for _ in range(5):
                saved.require_current(str(reference))
                saved.require_current(str(reference))
    assert checks == [reference, index, reference, index]
    assert "Verifying minimap2 index" in caplog.text


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX write watches")
def test_index_check_shares_a_watched_reference_digest_until_forced(
    reference, monkeypatch, request
):
    import shutil

    from wgsextract_cli.core import storage_placement
    from wgsextract_cli.core.alignment import minimap2_index as mmi
    from wgsextract_cli.core.ref_library import download_manifest

    build(reference)
    if sys.platform == "darwin":
        if int(os.uname().release.split(".")[0]) < 25:
            pytest.skip("checksums are reused on exFAT from macOS 26")
        drive = request.getfixturevalue("exfat_volume")
        for suffix in ("", ".fai", ".map-ont.mmi", ".map-ont.mmi.json"):
            shutil.copyfile(f"{reference}{suffix}", drive / f"{reference.name}{suffix}")
        reference = drive / reference.name
        os.utime(reference, (1_700_000_000, 1_700_000_000))
    else:
        monkeypatch.setattr(
            storage_placement, "local_write_notifications", lambda _: True
        )
        for module in (mmi, download_manifest):
            monkeypatch.setattr(module, "reliable_change_times", lambda _: False)
    download_manifest.clear_digest_cache()
    digest = mmi.file_digest
    checks = []

    def observed(path, *args, **kwargs):
        checks.append(path)
        return digest(path, *args, **kwargs)

    monkeypatch.setattr(mmi, "file_digest", observed)
    monkeypatch.setattr(download_manifest, "file_digest", observed)
    download_manifest.cached_file_sha256(reference, None)
    saved = mmi.select_index(str(reference), "map-ont")
    assert checks.count(reference) == 1
    assert saved.current(str(reference), force=True)
    assert checks.count(reference) == 2


def test_index_check_rejects_a_mapped_write_that_file_times_miss(
    reference, monkeypatch, caplog
):
    """A page that is already dirty can change again without a new file time."""
    from wgsextract_cli.core.alignment import minimap2_index as mmi
    from wgsextract_cli.core.ref_library import download_manifest

    build(reference)
    # As when the index, but not the FASTA, is on a drive with coarse times.
    monkeypatch.setattr(mmi, "reliable_change_times", lambda _: False)
    monkeypatch.setattr(download_manifest, "reliable_change_times", lambda _: True)
    with reference.open("r+b") as stream:
        mapping = mmap.mmap(stream.fileno(), 0)
    with mapping:
        mapping[-2] = mapping[-2]
        download_manifest.clear_digest_cache()
        download_manifest.cached_file_sha256(reference, None)
        mapping[-2] = ord("A") if mapping[-2] != ord("A") else ord("C")
        assert mmi.select_index(str(reference), "map-ont") is None
    assert "reference checksum changed" in caplog.text


def test_index_without_modification_time_falls_back(reference, monkeypatch, caplog):
    from wgsextract_cli.core.alignment import minimap2_index as mmi

    index = build(reference)
    key = mmi.digest_cache_key

    def missing_time(path):
        identity = key(path)
        if path == index:
            return (*identity[:4], 0, *identity[5:])
        return identity

    monkeypatch.setattr(mmi, "digest_cache_key", missing_time)
    assert mmi.select_index(str(reference), "map-ont") is None
    assert "cannot verify local file identity" in caplog.text


def test_exfat_without_exclusive_rename_publishes_recovers_and_retires(
    reference, monkeypatch
):
    import errno

    from wgsextract_cli.core import atomic_output
    from wgsextract_cli.core.alignment import minimap2_index as mmi
    from wgsextract_cli.core.ref_library import index_retirement, removal

    def unsupported(*args):
        raise OSError(errno.ENOTSUP, "exclusive rename unsupported")

    monkeypatch.setattr(atomic_output, "rename_noreplace", unsupported)
    monkeypatch.setattr(index_retirement, "rename_noreplace", unsupported)
    index = build(reference)
    index.unlink()
    assert build(reference) == index
    assert mmi.select_index(str(reference), "map-ont").path == index
    removal.remove_genome(reference.parent, reference.name)
    assert not index.exists()
    assert not Path(f"{index}.json").exists()


@pytest.mark.skipif(
    not Path("/proc/self/fd").is_dir(), reason="Linux open file descriptors"
)
def test_mapping_pins_exfat_inode_through_final_identity_check(reference, monkeypatch):
    """Linux exFAT can assign another inode once the last handle closes.

    Simulate eviction during the sort, after minimap2 closed its own handle.
    A live descriptor prevents that eviction. No privileged mount is needed.
    """
    from wgsextract_cli.core.alignment import minimap2_index as mmi

    index = build(reference)
    saved = mmi.select_index(str(reference), "map-ont")
    key = mmi.digest_cache_key

    def pinned():
        return any(
            p.resolve() == index.resolve() for p in Path("/proc/self/fd").iterdir()
        )

    checks = []

    def evict(path):
        identity = key(path)
        if path == index:
            checks.append(pinned())
            if not checks[-1]:
                return (*identity[:2], identity[2] + 1, *identity[3:])
        return identity

    monkeypatch.setattr(mmi, "digest_cache_key", evict)
    with saved.mapping(str(reference)):
        assert pinned()
    assert checks == [True, True]
    assert not pinned()

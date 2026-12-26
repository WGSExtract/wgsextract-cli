"""Regression tests for CLI-13: stat-validated TOFU FASTA SHA-256 caching."""

from __future__ import annotations

import hashlib
import json
import mmap
import os
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from typing import Any
from unittest.mock import Mock

import pytest

from wgsextract_cli.core import storage_placement
from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.ref_library import download_manifest, download_watch
from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
from wgsextract_cli.core.results import CommandResult, collecting


@pytest.fixture(autouse=True)
def _reliable_change_times(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests cover reuse, whatever file system the test folder is on."""
    monkeypatch.setattr(
        download_manifest, "reliable_change_times", lambda _paths: True, raising=False
    )


def _write_fasta_and_manifest(
    genomes_dir: Path, name: str, content: bytes
) -> tuple[Path, Path]:
    genomes_dir.mkdir(parents=True, exist_ok=True)
    fasta = genomes_dir / name
    fasta.write_bytes(content)
    seq_len = sum(
        len(line) for line in content.splitlines() if not line.startswith(b">")
    )
    fasta.with_name(f"{name}.fai").write_text(
        f"chr1\t{seq_len}\t6\t{seq_len}\t{seq_len + 1}\n",
        encoding="utf-8",
    )
    digest = hashlib.sha256(content).hexdigest()
    manifest = download_manifest.manifest_path(fasta)
    manifest.write_text(
        json.dumps(
            {
                "verification": "trust-on-first-use",
                "url_sha256": hashlib.sha256(
                    b"https://example.invalid/ref.fa"
                ).hexdigest(),
                "sha256": digest,
                "size": len(content),
                "etag": None,
            }
        ),
        encoding="utf-8",
    )
    return fasta, manifest


def test_reference_library_caches_tofu_fasta_hash_and_invalidates_on_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    download_manifest.clear_digest_cache()
    monkeypatch.setattr(storage_placement, "local_write_notifications", lambda _: True)
    reflib = tmp_path / "reflib"
    fasta, manifest = _write_fasta_and_manifest(
        reflib / "genomes", "hg38.fa", b">chr1\nACGTACGT\n"
    )
    # Windows cannot rule out open writable mappings.
    unchanged_reads = [fasta] if sys.platform == "win32" else []

    calls: list[Path] = []
    real_file_digest = download_manifest.file_digest

    def counting_digest(
        path: Path, cancel: Any = None, **kwargs: Any
    ) -> tuple[str, int]:
        calls.append(path)
        return real_file_digest(path, cancel, **kwargs)

    monkeypatch.setattr(download_manifest, "file_digest", counting_digest)

    # First ReferenceLibrary construction hashes the FASTA once.
    first_result = CommandResult("test")
    with collecting(first_result):
        lib1 = ReferenceLibrary(str(reflib), None)
    assert lib1.fasta == str(fasta)
    assert calls == [fasta]
    assert any(w.code == "download_trust_on_first_use" for w in first_result.warnings)

    # A second construction still warns, even on a cache hit.
    calls.clear()
    second_result = CommandResult("test")
    with collecting(second_result):
        lib2 = ReferenceLibrary(str(reflib), None)
    assert lib2.fasta == str(fasta)
    assert calls == unchanged_reads
    assert any(w.code == "download_trust_on_first_use" for w in second_result.warnings)

    # Modifying content (different size) invalidates cache and detects corruption.
    calls.clear()
    fasta.write_bytes(b">chr1\nACGTACGTAAAA\n")
    with pytest.raises(WGSExtractError, match="does not match the SHA-256"):
        ReferenceLibrary(str(reflib), None)
    assert calls == [fasta]

    # Restoring original bytes via atomic rename (new inode) requires a new hash.
    calls.clear()
    staged = fasta.with_name("hg38.fa.new")
    staged.write_bytes(b">chr1\nACGTACGT\n")
    os.replace(staged, fasta)
    lib3 = ReferenceLibrary(str(reflib), None)
    assert lib3.fasta == str(fasta)
    assert calls == [fasta]

    calls.clear()
    lib4 = ReferenceLibrary(str(reflib), None)
    assert lib4.fasta == str(fasta)
    assert calls == unchanged_reads

    # Same-size overwrite with shifted mtime invalidates cache and detects corruption.
    calls.clear()
    st_before = fasta.stat()
    fasta.write_bytes(b">chr1\nTTTTTTTT\n")
    os.utime(fasta, ns=(st_before.st_atime_ns, st_before.st_mtime_ns + 2_000_000_000))
    with pytest.raises(WGSExtractError, match="does not match the SHA-256"):
        ReferenceLibrary(str(reflib), None)
    assert calls == [fasta]

    # Manifest change is still checked even when the FASTA digest is cached.
    calls.clear()
    fasta.write_bytes(b">chr1\nACGTACGT\n")
    ReferenceLibrary(str(reflib), None)
    assert calls == [fasta]
    calls.clear()
    record = json.loads(manifest.read_text(encoding="utf-8"))
    record["sha256"] = "0" * 64
    manifest.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(WGSExtractError, match="does not match the SHA-256"):
        ReferenceLibrary(str(reflib), None)
    assert calls == unchanged_reads


def test_digest_cache_bypasses_missing_identity_and_windows_even_with_change_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    download_manifest.clear_digest_cache()
    fasta, _manifest = _write_fasta_and_manifest(
        tmp_path / "genomes", "hg38.fa", b">chr1\nACGTACGT\n"
    )

    real_file_digest = download_manifest.file_digest
    digest_calls = 0

    def counting_digest(
        path: Path, cancel: Any = None, **kwargs: Any
    ) -> tuple[str, int]:
        nonlocal digest_calls
        digest_calls += 1
        return real_file_digest(path, cancel, **kwargs)

    monkeypatch.setattr(download_manifest, "file_digest", counting_digest)

    # 1. Zero dev/ino metadata bypasses caching completely.
    real_stat = os.stat
    real_fstat = os.fstat
    fasta_stat = real_stat(fasta)

    def _zero_id(st: os.stat_result) -> os.stat_result:
        return os.stat_result(
            (
                st.st_mode,
                0,  # st_ino
                0,  # st_dev
                st.st_nlink,
                st.st_uid,
                st.st_gid,
                st.st_size,
                st.st_atime,
                st.st_mtime,
                st.st_ctime,
            )
        )

    def zero_identity_stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        st = real_stat(path, *args, **kwargs)
        if Path(path).resolve() == fasta.resolve():
            return _zero_id(st)
        return st

    def zero_identity_fstat(fd: int) -> os.stat_result:
        st = real_fstat(fd)
        if (st.st_dev, st.st_ino) == (fasta_stat.st_dev, fasta_stat.st_ino):
            return _zero_id(st)
        return st

    with monkeypatch.context() as patch:
        patch.setattr(download_manifest.os, "stat", zero_identity_stat)
        patch.setattr(download_manifest.os, "fstat", zero_identity_fstat)
        assert download_manifest.digest_cache_key(fasta) is None
        assert download_manifest.verify_if_recorded(fasta) is True
        assert download_manifest.verify_if_recorded(fasta) is True
        assert digest_calls == 2

    # 2. On Windows without NTFS FileBasicInfo.ChangeTime, caching is bypassed.
    download_manifest.clear_digest_cache()
    digest_calls = 0
    with monkeypatch.context() as patch:
        patch.setattr(download_manifest.sys, "platform", "win32")
        patch.setattr(download_manifest, "fd_change_time", lambda _fd: None)
        assert download_manifest.digest_cache_key(fasta) is None
        assert download_manifest.verify_if_recorded(fasta) is True
        assert download_manifest.verify_if_recorded(fasta) is True
        assert digest_calls == 2

    # 3. Even a valid Windows ChangeTime can stay the same after a mapped write.
    download_manifest.clear_digest_cache()
    digest_calls = 0
    fake_change_time = 1000

    with monkeypatch.context() as patch:
        patch.setattr(download_manifest.sys, "platform", "win32")
        patch.setattr(download_manifest, "fd_change_time", lambda _fd: fake_change_time)

        assert download_manifest.verify_if_recorded(fasta) is True
        assert download_manifest.verify_if_recorded(fasta) is True
        assert digest_calls == 2

        # In-place same-size edit with restored mtime; simulate Windows where
        # st_ctime_ns (creation time) and ChangeTime both stay constant.
        before = real_stat(fasta)
        with fasta.open("r+b") as fh:
            fh.seek(0)
            fh.write(b">chr1\nTTTTTTTT\n")
        os.utime(fasta, ns=(before.st_atime_ns, before.st_mtime_ns))

        # Freeze stat's st_ctime_ns to creation time (like Windows).
        def win_creation_stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
            st = real_stat(path, *args, **kwargs)
            if Path(path).resolve() == fasta.resolve():
                return before
            return st

        patch.setattr(download_manifest.os, "stat", win_creation_stat)
        patch.setattr(download_manifest.os, "fstat", lambda _fd: before)
        with pytest.raises(WGSExtractError, match="does not match the SHA-256"):
            download_manifest.verify_if_recorded(fasta)
        assert digest_calls == 3


def test_file_digest_and_verify_detect_file_replacement_mid_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    download_manifest.clear_digest_cache()
    fasta, _manifest = _write_fasta_and_manifest(
        tmp_path / "genomes", "hg38.fa", b">chr1\nACGTACGT\n"
    )

    real_stream_digest = download_manifest.stream_digest
    read_attempts = 0

    def _mutate_mid_hash(payload: bytes, suffix: str) -> None:
        if os.name == "nt":
            # Windows refuses os.replace over an open handle; mutate in place with
            # a distinct length so st_size changes reliably during hashing.
            fasta.write_bytes(payload)
        else:
            staged = fasta.with_name(f"hg38.fa.{suffix}")
            staged.write_bytes(payload)
            os.replace(staged, fasta)

    # 1. Transient replacement/mutation mid-hash: first read sees old handle's
    #    valid bytes while the path changes to corrupted bytes. Hashing must
    #    detect the unstable read, retry, and report the mismatch rather than
    #    returning the stale digest of the replaced handle.
    def replace_once_mid_hash(
        stream: Any, cancel: Any = None, *, name: str
    ) -> tuple[str, int]:
        nonlocal read_attempts
        read_attempts += 1
        result = real_stream_digest(stream, cancel, name=name)
        if read_attempts == 1:
            _mutate_mid_hash(b">chr1\nGGGGGGGGGG\n", "corrupt")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(download_manifest, "stream_digest", replace_once_mid_hash)
        with pytest.raises(WGSExtractError, match="does not match the SHA-256"):
            download_manifest.verify_if_recorded(fasta)
    assert read_attempts >= 2

    # 2. Persistent mutation on every attempt fails closed with OSError after
    #    bounded retries instead of returning a stale digest.
    download_manifest.clear_digest_cache()
    fasta.write_bytes(b">chr1\nACGTACGT\n")
    always_attempts = 0

    def replace_every_read(
        stream: Any, cancel: Any = None, *, name: str
    ) -> tuple[str, int]:
        nonlocal always_attempts
        always_attempts += 1
        result = real_stream_digest(stream, cancel, name=name)
        _mutate_mid_hash(
            f">chr1\nACGT{'A' * always_attempts}{always_attempts:04d}\n".encode(),
            f"race.{always_attempts}",
        )
        return result

    with monkeypatch.context() as patch:
        patch.setattr(download_manifest, "stream_digest", replace_every_read)
        with pytest.raises(OSError, match="File changed while computing SHA-256"):
            download_manifest.verify_if_recorded(fasta)
    assert always_attempts == download_manifest._MAX_UNSTABLE_HASH_RETRIES + 1


def _report_change_time(
    monkeypatch: pytest.MonkeyPatch, file: Path, change_time: Callable[[], int]
) -> None:
    """Give ``file`` the change time that a coarser file system would report."""
    info = file.stat()
    target = (info.st_dev, info.st_ino)

    def coarse(real: Callable[..., os.stat_result]) -> Callable[..., os.stat_result]:
        def read(*args: Any, **kwargs: Any) -> os.stat_result:
            found = real(*args, **kwargs)
            if (found.st_dev, found.st_ino) != target:
                return found
            fields, extra = found.__reduce__()[1]
            return os.stat_result(fields, {**extra, "st_ctime_ns": change_time()})

        return read

    monkeypatch.setattr(os, "stat", coarse(os.stat))
    monkeypatch.setattr(os, "fstat", coarse(os.fstat))


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_1901_same_size_rewrite_within_one_file_time_step_is_hashed_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    """Windows file times advance every 15.6 ms, so two quick writes can share one."""
    download_manifest.clear_digest_cache()
    good, bad = b">chr1\nACGTACGT\n", b">chr1\nTTTTTTTT\n"
    fasta, _manifest = _write_fasta_and_manifest(tmp_path / "genomes", "hg38.fa", good)
    step = 15_625_000
    clock = 1_800_000_000 * 10**9 // step * step
    change_time = 0

    def write(content: bytes) -> None:
        nonlocal change_time
        fasta.write_bytes(content)
        stamp = clock // step * step
        os.utime(fasta, ns=(stamp, stamp))
        change_time = (
            stamp // 100 + 116_444_736_000_000_000 if platform == "win32" else stamp
        )

    def sleep(seconds: float) -> None:
        nonlocal clock
        clock += round(seconds * 1e9)

    monkeypatch.setattr(download_manifest.sys, "platform", platform)
    _report_change_time(monkeypatch, fasta, lambda: change_time)
    monkeypatch.setattr(download_manifest, "fd_change_time", lambda _fd: change_time)
    # POSIX's own change time would tell the two writes apart.
    monkeypatch.setattr(download_manifest, "stat_identity_time_ns", lambda _info: 0)
    monkeypatch.setattr(time, "time_ns", lambda: clock)
    monkeypatch.setattr(time, "sleep", sleep)

    write(good)
    assert download_manifest.verify_if_recorded(fasta) is True
    write(bad)
    try:
        download_manifest.verify_if_recorded(fasta)
    except WGSExtractError as error:
        assert "does not match the SHA-256" in str(error)
    else:
        pytest.fail("changed bytes passed the check of the bytes they replaced")
    write(good)
    try:
        assert download_manifest.verify_if_recorded(fasta) is True
    except WGSExtractError as error:
        pytest.fail(f"restored bytes were refused: {error}")


@pytest.mark.parametrize(
    ("phase", "reliable"),
    [(0, True), (300_000_000, False)],
    ids=["whole-seconds", "unknown-file-system"],
)
def test_1901_rewrites_within_a_two_second_file_time_are_hashed_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: int, reliable: bool
) -> None:
    """FAT keeps times in steps of two seconds, far longer than any wait."""
    download_manifest.clear_digest_cache()
    good, bad = b">chr1\nACGTACGT\n", b">chr1\nTTTTTTTT\n"
    fasta, _manifest = _write_fasta_and_manifest(tmp_path / "genomes", "hg38.fa", good)
    step = 2 * 10**9
    clock = 1_800_000_000 * 10**9 + phase
    stamp = clock

    def write(content: bytes) -> None:
        nonlocal clock, stamp
        clock += 100_000_000
        stamp = (clock - phase) // step * step + phase
        fasta.write_bytes(content)
        os.utime(fasta, ns=(stamp, stamp))

    def sleep(seconds: float) -> None:
        nonlocal clock
        clock += round(seconds * 1e9)

    monkeypatch.setattr(download_manifest.sys, "platform", "linux")
    _report_change_time(monkeypatch, fasta, lambda: stamp)
    monkeypatch.setattr(download_manifest, "stat_identity_time_ns", lambda _info: 0)
    monkeypatch.setattr(
        download_manifest,
        "reliable_change_times",
        lambda _paths: reliable,
        raising=False,
    )
    monkeypatch.setattr(time, "time_ns", lambda: clock)
    monkeypatch.setattr(time, "sleep", sleep)

    write(good)
    first = download_manifest.digest_cache_key(fasta)
    assert download_manifest.verify_if_recorded(fasta) is True
    write(bad)
    assert download_manifest.digest_cache_key(fasta) == first
    try:
        download_manifest.verify_if_recorded(fasta)
    except WGSExtractError as error:
        assert "does not match the SHA-256" in str(error)
    else:
        pytest.fail("changed bytes passed the check of the bytes they replaced")


@pytest.mark.skipif(sys.platform != "linux", reason="Linux file leases")
def test_coarse_time_digest_is_shared_until_a_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fasta, _ = _write_fasta_and_manifest(tmp_path, "hg38.fa", b">chr1\nACGT\n")
    key = download_manifest.digest_cache_key(fasta)
    assert key is not None
    monkeypatch.setattr(download_manifest, "digest_cache_key", lambda _: key)
    monkeypatch.setattr(download_manifest, "reliable_change_times", lambda _: False)
    monkeypatch.setattr(
        storage_placement, "local_write_notifications", lambda _: True, raising=False
    )
    digest = Mock(wraps=download_manifest.file_digest)
    monkeypatch.setattr(download_manifest, "file_digest", digest)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert all(pool.map(download_manifest.verify_if_recorded, [fasta] * 3))
    assert digest.call_count == 1

    fasta.write_bytes(b">chr1\nTTTT\n")
    with pytest.raises(WGSExtractError, match="does not match the SHA-256"):
        download_manifest.verify_if_recorded(fasta)
    assert digest.call_count == 2


@pytest.mark.skipif(sys.platform != "linux", reason="Linux file leases")
@pytest.mark.parametrize("during_setup", [True, False], ids=["setup", "reuse"])
def test_coarse_time_digest_rehashes_when_watch_target_differs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, during_setup: bool
) -> None:
    fasta, _ = _write_fasta_and_manifest(tmp_path, "hg38.fa", b">chr1\nACGT\n")
    other = tmp_path / "other.fa"
    other.write_bytes(fasta.read_bytes())
    real_open = os.open

    def open_wrong_inode(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        target = other if path in (fasta, str(fasta)) else path
        return real_open(target, flags, *args, **kwargs)

    monkeypatch.setattr(download_manifest, "reliable_change_times", lambda _: False)
    monkeypatch.setattr(storage_placement, "local_write_notifications", lambda _: True)
    digest = Mock(wraps=download_manifest.file_digest)
    monkeypatch.setattr(download_manifest, "file_digest", digest)

    if during_setup:
        monkeypatch.setattr(os, "open", open_wrong_inode)
    assert download_manifest.verify_if_recorded(fasta)
    if not during_setup:
        monkeypatch.setattr(os, "open", open_wrong_inode)
    assert download_manifest.verify_if_recorded(fasta)
    assert digest.call_count == 2
    before = fasta.stat()
    fasta.write_bytes(b">chr1\nTTTT\n")
    os.utime(fasta, ns=(before.st_atime_ns, before.st_mtime_ns))
    with pytest.raises(WGSExtractError, match="does not match the SHA-256"):
        download_manifest.verify_if_recorded(fasta)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux file leases")
@pytest.mark.parametrize("swapped_during", ["watch", "hash"])
def test_coarse_time_digest_survives_a_folder_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, swapped_during: str
) -> None:
    """Renaming a parent folder replaces a file without changing it or its watch."""
    good, bad = b">chr1\nACGT\n", b">chr1\nTTTT\n"
    library, other = tmp_path / "library", tmp_path / "other"
    fasta, _ = _write_fasta_and_manifest(library, "hg38.fa", good)
    _write_fasta_and_manifest(other, "hg38.fa", good)
    if swapped_during == "hash":
        fasta.write_bytes(bad)

    def swap() -> None:
        library.rename(tmp_path / "aside")
        other.rename(library)
        (tmp_path / "aside").rename(other)

    def swap_around(module: Any, name: str) -> None:
        real = getattr(module, name)

        def swapped(*args: Any, **kwargs: Any) -> Any:
            monkeypatch.setattr(module, name, real)
            swap()
            try:
                return real(*args, **kwargs)
            finally:
                swap()

        monkeypatch.setattr(module, name, swapped)

    monkeypatch.setattr(download_manifest, "reliable_change_times", lambda _: False)
    monkeypatch.setattr(storage_placement, "local_write_notifications", lambda _: True)
    if swapped_during == "watch":
        swap_around(download_manifest, "watch_writes")
        assert download_manifest.verify_if_recorded(fasta)
        # Report the times of the verified file, as a coarse clock would.
        key = download_manifest.digest_cache_key(fasta)
        monkeypatch.setattr(download_manifest, "digest_cache_key", lambda _: key)
        fasta.write_bytes(bad)
    else:
        swap_around(download_manifest, "file_digest")
    with pytest.raises(WGSExtractError, match="does not match the SHA-256"):
        download_manifest.verify_if_recorded(fasta)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux native exFAT")
def test_native_exfat_download_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mounts = storage_placement.linux_mounts()
    folder = PurePosixPath(tmp_path)
    filesystem, _ = next(
        (mounts[p] for p in (folder, *folder.parents) if p in mounts), ("", "")
    )
    if filesystem != "exfat":
        pytest.skip("run with --basetemp on a native Linux exFAT mount")
    fasta, _ = _write_fasta_and_manifest(tmp_path, "hg38.fa", b">chr1\nACGT\n")
    monkeypatch.setattr(
        download_manifest,
        "reliable_change_times",
        storage_placement.reliable_change_times,
    )
    digest = Mock(wraps=download_manifest.file_digest)
    monkeypatch.setattr(download_manifest, "file_digest", digest)

    assert download_manifest.verify_if_recorded(fasta)
    assert download_manifest.verify_if_recorded(fasta)
    assert digest.call_count == 1
    before = fasta.stat()
    fasta.write_bytes(b">chr1\nTTTT\n")
    os.utime(fasta, ns=(before.st_atime_ns, before.st_mtime_ns))
    with pytest.raises(WGSExtractError, match="does not match the SHA-256"):
        download_manifest.verify_if_recorded(fasta)
    assert digest.call_count == 2


@pytest.mark.parametrize("close_writer", [False, True], ids=["live", "closed"])
def test_verify_if_recorded_rejects_a_write_through_an_existing_mapping(
    tmp_path: Path, close_writer: bool
) -> None:
    fasta, _ = _write_fasta_and_manifest(tmp_path, "hg38.fa", b">chr1\nACGT\n")
    with fasta.open("r+b") as stream:
        mapping = mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_WRITE)
    with mapping:
        # Dirty the page before hashing. Linux may timestamp only the first write.
        mapping[6] = ord("A")
        assert download_manifest.verify_if_recorded(fasta)
        mapping[6] = ord("T")
        if close_writer:
            mapping.close()
        with pytest.raises(WGSExtractError, match="does not match the SHA-256"):
            download_manifest.verify_if_recorded(fasta)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS mapped write flush")
def test_failing_flush_prevents_reuse_of_a_cached_checksum(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fasta, _ = _write_fasta_and_manifest(tmp_path, "hg38.fa", b">chr1\nACGT\n")
    digest = Mock(wraps=download_manifest.file_digest)
    monkeypatch.setattr(download_manifest, "file_digest", digest)
    assert download_manifest.verify_if_recorded(fasta)
    monkeypatch.setattr(os, "fsync", Mock(side_effect=OSError("I/O")))
    assert download_manifest.verify_if_recorded(fasta)
    assert digest.call_count == 2


@pytest.mark.skipif(sys.platform != "linux", reason="Linux file leases")
def test_coarse_time_digest_rejects_a_second_mapped_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fasta, _ = _write_fasta_and_manifest(tmp_path, "hg38.fa", b">chr1\nACGT\n")
    monkeypatch.setattr(download_manifest, "reliable_change_times", lambda _: False)
    monkeypatch.setattr(storage_placement, "local_write_notifications", lambda _: True)
    with fasta.open("r+b") as stream:
        mapping = mmap.mmap(stream.fileno(), 0, flags=mmap.MAP_SHARED, trackfd=False)
    with mapping:
        mapping[6] = ord("A")
        key = download_manifest.digest_cache_key(fasta)
        assert key is not None
        monkeypatch.setattr(download_manifest, "digest_cache_key", lambda _: key)
        assert download_manifest.verify_if_recorded(fasta)
        mapping[6] = ord("T")
        with pytest.raises(WGSExtractError, match="does not match the SHA-256"):
            download_manifest.verify_if_recorded(fasta)


reuses_on_exfat = pytest.mark.skipif(
    sys.platform == "darwin" and int(os.uname().release.split(".")[0]) < 25,
    reason="checksums are reused on exFAT from macOS 26",
)


@pytest.fixture
def exfat_download(
    exfat_volume: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Mock]:
    """An old download on a real exFAT drive, and a count of its hashes."""
    download_manifest.clear_digest_cache()
    fasta, _ = _write_fasta_and_manifest(exfat_volume, "hg38.fa", b">chr1\nACGT\n")
    os.utime(fasta, ns=(1_800_000_000 * 10**9, 1_700_000_000 * 10**9))
    monkeypatch.setattr(
        download_manifest,
        "reliable_change_times",
        storage_placement.reliable_change_times,
    )
    digest = Mock(wraps=download_manifest.file_digest)
    monkeypatch.setattr(download_manifest, "file_digest", digest)
    return fasta, digest


@reuses_on_exfat
def test_exfat_digest_is_shared_until_a_restored_time_rewrite(
    exfat_download: tuple[Path, Mock],
) -> None:
    fasta, digest = exfat_download
    before = fasta.stat()
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert all(pool.map(download_manifest.verify_if_recorded, [fasta] * 4))
    assert digest.call_count == 1

    # Truncating would give the file another ID, so overwrite it in place.
    with fasta.open("r+b") as stream:
        stream.write(b">chr1\nTTTT\n")
    os.utime(fasta, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = fasta.stat()
    assert (after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns) == (
        before.st_ino,
        before.st_size,
        before.st_mtime_ns,
        before.st_ctime_ns,
    )
    with pytest.raises(WGSExtractError, match="does not match the SHA-256"):
        download_manifest.verify_if_recorded(fasta)


@reuses_on_exfat
@pytest.mark.parametrize("written_back", [False, True], ids=["live", "times-restored"])
def test_exfat_digest_rejects_another_programs_mapped_write(
    exfat_download: tuple[Path, Mock], written_back: bool
) -> None:
    """The mapping predates the check, so no event reports a later write to it."""
    fasta, digest = exfat_download
    writer = """
import mmap, os, sys
with open(sys.argv[1], "r+b") as stream:
    mapping = mmap.mmap(stream.fileno(), 0)
before = os.stat(sys.argv[1])
print("mapped", flush=True)
sys.stdin.readline()
mapping[6] = ord("T")
if sys.argv[2] == "True":
    mapping.flush()
    os.utime(sys.argv[1], ns=(before.st_atime_ns, before.st_mtime_ns))
print("written", flush=True)
sys.stdin.readline()
"""
    with subprocess.Popen(
        [sys.executable, "-c", writer, str(fasta), str(written_back)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as process:
        assert process.stdin is not None and process.stdout is not None
        try:
            assert process.stdout.readline() == "mapped\n"
            before = fasta.stat()
            assert download_manifest.verify_if_recorded(fasta)
            assert download_manifest.verify_if_recorded(fasta)
            assert digest.call_count == 1
            process.stdin.write("\n")
            process.stdin.flush()
            assert process.stdout.readline() == "written\n"
            assert fasta.stat().st_mtime_ns == before.st_mtime_ns
            with pytest.raises(WGSExtractError, match="does not match the SHA-256"):
                download_manifest.verify_if_recorded(fasta)
        finally:
            process.kill()


@reuses_on_exfat
def test_exfat_mapped_write_changes_file_times_once_flushed(
    exfat_download: tuple[Path, Mock],
) -> None:
    fasta, _ = exfat_download
    with fasta.open("r+b") as stream:
        mapping = mmap.mmap(stream.fileno(), 0)
    with mapping, fasta.open("rb") as reader:
        before = os.fstat(reader.fileno())
        mapping[6] = ord("T")
        assert os.fstat(reader.fileno()).st_mtime_ns == before.st_mtime_ns
        download_watch._flush_mapped_writes(reader.fileno(), before.st_size)
        assert os.fstat(reader.fileno()).st_mtime_ns != before.st_mtime_ns


def test_exfat_digest_rejects_a_folder_swap(
    exfat_download: tuple[Path, Mock], exfat_volume: Path
) -> None:
    """Renaming a parent folder replaces a file without an event on it."""
    fasta, _ = exfat_download
    library, other = exfat_volume / "library", exfat_volume / "other"
    stamp = fasta.stat().st_mtime_ns
    for folder, content in ((library, b">chr1\nACGT\n"), (other, b">chr1\nTTTT\n")):
        path, manifest = _write_fasta_and_manifest(folder, "hg38.fa", content)
        os.utime(path, ns=(stamp, stamp))
        manifest.write_bytes(download_manifest.manifest_path(fasta).read_bytes())
    assert download_manifest.verify_if_recorded(library / "hg38.fa")
    library.rename(exfat_volume / "aside")
    other.rename(library)
    with pytest.raises(WGSExtractError, match="does not match the SHA-256"):
        download_manifest.verify_if_recorded(library / "hg38.fa")


@reuses_on_exfat
@pytest.mark.parametrize(
    ("age_ns", "whole_second", "hashes"),
    [(10**9, True, 2), (3 * 10**9, True, 1), (-(10**9), False, 2)],
    ids=["within-coarse-step", "settled", "future"],
)
def test_exfat_digest_needs_a_time_that_a_write_must_change(
    exfat_download: tuple[Path, Mock],
    monkeypatch: pytest.MonkeyPatch,
    age_ns: int,
    whole_second: bool,
    hashes: int,
) -> None:
    fasta, digest = exfat_download
    stamp = 1_700_000_000 * 10**9 + (0 if whole_second else 500_000_000)
    os.utime(fasta, ns=(stamp, stamp))
    monkeypatch.setattr(time, "time_ns", lambda: stamp + age_ns)
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    assert download_manifest.verify_if_recorded(fasta)
    assert download_manifest.verify_if_recorded(fasta)
    assert digest.call_count == hashes


def _rewrite_and_restore_times(file: Path, content: bytes) -> None:
    before = file.stat()
    with file.open("r+b") as stream:
        stream.write(content)
    os.utime(file, ns=(before.st_atime_ns, before.st_mtime_ns))


def test_exfat_digest_is_not_kept_on_unreuses_on_exfat(
    exfat_download: tuple[Path, Mock], monkeypatch: pytest.MonkeyPatch
) -> None:
    fasta, digest = exfat_download
    monkeypatch.setattr(os, "uname", lambda: Mock(release="24.6.0"))
    assert download_manifest.verify_if_recorded(fasta)
    assert download_manifest.verify_if_recorded(fasta)
    assert digest.call_count == 2
    _rewrite_and_restore_times(fasta, b">chr1\nTTTT\n")
    with pytest.raises(WGSExtractError, match="does not match the SHA-256"):
        download_manifest.verify_if_recorded(fasta)


def test_exfat_mount_is_recognized_in_another_case(
    exfat_download: tuple[Path, Mock], exfat_mount: Path
) -> None:
    """macOS finds /volumes/usb, but its mount list says /Volumes/USB."""
    fasta, _ = exfat_download
    respelled = exfat_mount.with_name("MOUNT") / fasta.relative_to(exfat_mount)
    if not respelled.exists():
        pytest.skip("the test folder's volume is case-sensitive")
    stamp = 1_700_000_000 * 10**9 + 500_000_000
    os.utime(respelled, ns=(stamp, stamp))
    assert not storage_placement.reliable_change_times([respelled])
    assert download_manifest.verify_if_recorded(respelled)
    _rewrite_and_restore_times(respelled, b">chr1\nTTTT\n")
    with pytest.raises(WGSExtractError, match="does not match the SHA-256"):
        download_manifest.verify_if_recorded(respelled)


def test_exfat_watch_setup_failure_rehashes(
    exfat_download: tuple[Path, Mock], monkeypatch: pytest.MonkeyPatch
) -> None:
    fasta, digest = exfat_download
    monkeypatch.setattr(os, "fsync", Mock(side_effect=OSError("I/O")))
    assert download_manifest.verify_if_recorded(fasta)
    assert download_manifest.verify_if_recorded(fasta)
    assert digest.call_count == 2


@pytest.mark.parametrize("polls_before_failure", [0, 1], ids=["after-hash", "reuse"])
def test_failed_watch_is_not_reported_as_a_changed_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, polls_before_failure: int
) -> None:
    fasta, _ = _write_fasta_and_manifest(tmp_path, "hg38.fa", b">chr1\nACGT\n")
    download_manifest.clear_digest_cache()
    polls = Mock(side_effect=[False] * polls_before_failure + [OSError("I/O")] * 9)
    watch = Mock(return_value=polls)
    monkeypatch.setattr(download_manifest, "watch_writes", watch)
    monkeypatch.setattr(download_manifest, "can_reuse_watched", lambda *_: True)
    monkeypatch.setattr(download_manifest, "reliable_change_times", lambda _: False)
    digest = Mock(wraps=download_manifest.file_digest)
    monkeypatch.setattr(download_manifest, "file_digest", digest)

    for _ in range(polls_before_failure):
        assert download_manifest.verify_if_recorded(fasta)
    assert download_manifest.verify_if_recorded(fasta)
    # One watched hash, then one fresh hash that is not kept.
    assert (digest.call_count, watch.call_count) == (2, 1)
    assert str(fasta.resolve()) not in download_manifest._DIGEST_CACHE

    fasta.write_bytes(b">chr1\nTTTT\n")
    with pytest.raises(WGSExtractError, match="does not match the SHA-256"):
        download_manifest.verify_if_recorded(fasta)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS vnode notifications")
@pytest.mark.parametrize("filesystem", ["msdos", None])
def test_macos_rehashes_downloads_on_fat_and_network_drives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, filesystem: str | None
) -> None:
    fasta, _ = _write_fasta_and_manifest(tmp_path, "hg38.fa", b">chr1\nACGT\n")
    monkeypatch.setattr(
        storage_placement, "macos_local_filesystem", lambda _fd: filesystem
    )
    monkeypatch.setattr(
        download_manifest,
        "reliable_change_times",
        storage_placement.reliable_change_times,
    )
    digest = Mock(wraps=download_manifest.file_digest)
    monkeypatch.setattr(download_manifest, "file_digest", digest)
    assert download_manifest.verify_if_recorded(fasta)
    assert download_manifest.verify_if_recorded(fasta)
    assert digest.call_count == 2


def test_unobservable_writes_require_a_new_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fasta, _ = _write_fasta_and_manifest(tmp_path, "hg38.fa", b">chr1\nACGT\n")
    monkeypatch.setattr(download_manifest, "reliable_change_times", lambda _: False)
    monkeypatch.setattr(
        storage_placement, "local_write_notifications", lambda _: False, raising=False
    )
    digest = Mock(wraps=download_manifest.file_digest)
    monkeypatch.setattr(download_manifest, "file_digest", digest)
    assert download_manifest.verify_if_recorded(fasta)
    assert download_manifest.verify_if_recorded(fasta)
    assert digest.call_count == 2


@reuses_on_exfat
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX fork")
def test_coarse_time_digest_does_not_survive_fork(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    if sys.platform == "darwin":
        fasta, _ = request.getfixturevalue("exfat_download")
    else:
        fasta, _ = _write_fasta_and_manifest(tmp_path, "hg38.fa", b">chr1\nACGT\n")
    # Fork a single-threaded interpreter, not the threaded pytest runner.
    check = """
import os, sys
from pathlib import Path
from unittest.mock import Mock
from wgsextract_cli.core import storage_placement
from wgsextract_cli.core.ref_library import download_manifest as dm

path = Path(sys.argv[1])
dm.reliable_change_times = lambda _: False
storage_placement.local_write_notifications = lambda _: True
dm.file_digest = Mock(wraps=dm.file_digest)
dm.verify_if_recorded(path)
dm.verify_if_recorded(path)
assert dm.file_digest.call_count == 1
pid = os.fork()
if not pid:
    dm.verify_if_recorded(path)
    os._exit(0 if dm.file_digest.call_count == 2 else 1)
assert os.waitpid(pid, 0)[1] == 0
"""
    subprocess.run([sys.executable, "-c", check, str(fasta)], check=True, timeout=30)

"""Pinned download checks share the guarded, process-local digest cache."""

from __future__ import annotations

import hashlib
import os
import sys
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock

import pytest

from wgsextract_cli.core import online_only, storage_placement
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.ref_library import (
    download_manifest,
    download_sha256,
    download_watch,
)
from wgsextract_cli.core.ref_library.downloads import verify_download_sha256


@pytest.fixture(autouse=True)
def _clear_digest_cache() -> Iterator[None]:
    download_manifest.clear_digest_cache()
    yield
    download_manifest.clear_digest_cache()


@pytest.mark.skipif(sys.platform not in {"linux", "darwin"}, reason="No write watch")
@pytest.mark.parametrize("change", ["content", "mtime", "identity"])
def test_verify_download_sha256_reuses_only_unchanged_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    path = tmp_path / "download.tar.gz"
    original = b"downloaded bytes"
    digest = hashlib.sha256(original).hexdigest()
    path.write_bytes(original)
    # Also exercise coarse-time volumes, where watch setup needs settled times.
    os.utime(path, (1_700_000_000, 1_700_000_000))
    snapshot = path.stat()
    exfat = False
    if sys.platform == "linux":
        if not storage_placement.local_write_notifications(path):
            pytest.skip("Temporary filesystem has no trusted local write notifications")
        if not download_watch.can_reuse_watched(
            str(path), snapshot.st_dev, snapshot.st_ino
        ):
            pytest.skip("Temporary filesystem does not support the writer-lease probe")
    elif not storage_placement.reliable_change_times([path]):
        with path.open("rb") as stream:
            exfat = storage_placement.macos_local_filesystem(stream.fileno()) == "exfat"
        if not exfat or int(os.uname().release.split(".")[0]) < 25:
            pytest.skip("Temporary filesystem needs macOS 26+ local exFAT for reuse")
    key = download_manifest.digest_cache_key(path)
    reads = Mock(wraps=download_manifest.stream_digest)
    monkeypatch.setattr(download_manifest, "stream_digest", reads)

    assert verify_download_sha256(str(path), digest)
    assert verify_download_sha256(str(path), digest.upper())
    assert reads.call_count == 1

    if change == "content":
        # Truncation changes the exFAT file ID, bypassing the write-watch check.
        with path.open("r+b") as stream:
            stream.write(b"changed contents")
        os.utime(path, ns=(snapshot.st_atime_ns, snapshot.st_mtime_ns))
        assert path.stat().st_ino == snapshot.st_ino
        if exfat:
            # With the entire identity unchanged, only the watch detects this edit.
            assert download_manifest.digest_cache_key(path) == key
    elif change == "mtime":
        os.utime(path, ns=(snapshot.st_atime_ns, snapshot.st_mtime_ns + 2_000_000_000))
    else:
        replacement = tmp_path / "replacement"
        replacement.write_bytes(original)
        os.utime(replacement, ns=(snapshot.st_atime_ns, snapshot.st_mtime_ns))
        replacement.replace(path)

    assert verify_download_sha256(str(path), digest) == (change != "content")
    assert reads.call_count == 2
    assert path.exists() == (change != "content")


def test_verify_download_sha256_rehashes_without_trustworthy_change_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "network-download"
    path.write_bytes(b"download")
    digest = hashlib.sha256(b"download").hexdigest()
    monkeypatch.setattr(download_manifest, "reliable_change_times", lambda _: False)
    monkeypatch.setattr(download_manifest, "watch_writes", lambda *a, **kw: None)
    reads = Mock(wraps=download_manifest.stream_digest)
    monkeypatch.setattr(download_manifest, "stream_digest", reads)

    assert verify_download_sha256(str(path), digest)
    assert verify_download_sha256(str(path), digest)
    assert reads.call_count == 2


def test_verify_sha256_opened_staging_file_does_not_reuse_path_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "staged-download"
    path.write_bytes(b"download")
    digest = hashlib.sha256(b"download").hexdigest()
    assert verify_download_sha256(str(path), digest)
    reads = Mock(wraps=download_sha256.stream_digest)
    monkeypatch.setattr(download_sha256, "stream_digest", reads)

    with path.open("rb") as opened:
        assert download_sha256.verify_sha256(str(path), digest, opened=opened)
        assert download_sha256.verify_sha256(str(path), digest, opened=opened)
    assert reads.call_count == 2


def test_verify_download_sha256_rechecks_expected_digest(
    tmp_path: Path,
) -> None:
    path = tmp_path / "download"
    path.write_bytes(b"download")
    assert verify_download_sha256(str(path), hashlib.sha256(b"download").hexdigest())
    assert not verify_download_sha256(str(path), "0" * 64)
    assert not path.exists()


def test_verify_download_sha256_does_not_read_cloud_placeholder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "cloud-download"
    path.write_bytes(b"download")
    digest = hashlib.sha256(b"download").hexdigest()
    assert verify_download_sha256(str(path), digest)
    monkeypatch.setattr(online_only, "is_cloud_offline_path", lambda _: True)
    reads = Mock(side_effect=AssertionError("Must not read placeholder bytes"))
    monkeypatch.setattr(download_manifest, "stream_digest", reads)

    with online_only.local_reads_only(), pytest.raises(OnlineOnlyError):
        verify_download_sha256(str(path), digest)
    reads.assert_not_called()

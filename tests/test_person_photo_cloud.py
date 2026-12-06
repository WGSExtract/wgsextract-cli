"""Tests that online-only Windows cloud person photos are never hydrated."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from wgsextract_cli.core.paths import (
    FILE_ATTRIBUTE_OFFLINE,
    FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
    FILE_ATTRIBUTE_RECALL_ON_OPEN,
    is_cloud_offline,
    is_cloud_offline_path,
)
from wgsextract_cli.core.person_photo import (
    PhotoChangedError,
    _detect_person_photo_windows,
    _open_person_photo_windows,
    detect_person_photo,
)
from wgsextract_cli.server.library_registry import LibraryRegistry
from wgsextract_cli.server.operations import PathGuard

PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)
JPEG_BYTES = (
    b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
)

_OFFLINE_ATTRS = (
    FILE_ATTRIBUTE_OFFLINE,
    FILE_ATTRIBUTE_RECALL_ON_OPEN,
    FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
)
_CLOUD_TAG = 0x9000001A


def _fake_stat(base: os.stat_result, *, attrs: int = 0, tag: int = 0) -> Any:
    return SimpleNamespace(
        st_mode=base.st_mode,
        st_ino=base.st_ino,
        st_dev=base.st_dev,
        st_nlink=base.st_nlink,
        st_uid=base.st_uid,
        st_gid=base.st_gid,
        st_size=base.st_size,
        st_atime=base.st_atime,
        st_mtime=base.st_mtime,
        st_ctime=base.st_ctime,
        st_atime_ns=base.st_atime_ns,
        st_mtime_ns=base.st_mtime_ns,
        st_ctime_ns=base.st_ctime_ns,
        st_file_attributes=attrs,
        st_reparse_tag=tag,
    )


@pytest.mark.parametrize("offline_attr", _OFFLINE_ATTRS)
def test_2191_is_cloud_offline_detects_offline_and_recall_attributes(
    tmp_path: Path, offline_attr: int
) -> None:
    sample = tmp_path / "photo.png"
    sample.write_bytes(PNG_BYTES)
    base = sample.lstat()

    assert is_cloud_offline(_fake_stat(base, attrs=offline_attr)) is True
    assert (
        is_cloud_offline(
            _fake_stat(
                base,
                attrs=stat.FILE_ATTRIBUTE_REPARSE_POINT | offline_attr,
                tag=_CLOUD_TAG,
            )
        )
        is True
    )
    # Hydrated cloud file (reparse point + cloud tag, without offline/recall flags).
    assert (
        is_cloud_offline(
            _fake_stat(
                base,
                attrs=stat.FILE_ATTRIBUTE_REPARSE_POINT | 0x20,
                tag=_CLOUD_TAG,
            )
        )
        is False
    )

    with (
        patch("wgsextract_cli.core.paths.sys.platform", "win32"),
        patch(
            "wgsextract_cli.core.paths.os.stat",
            return_value=_fake_stat(base, attrs=offline_attr),
        ),
    ):
        assert is_cloud_offline_path(sample) is True
    assert is_cloud_offline_path(tmp_path / "missing.png") is False


@pytest.mark.parametrize("offline_attr", _OFFLINE_ATTRS)
def test_2191_online_only_person_photo_is_skipped_without_opening(
    tmp_path: Path, offline_attr: int
) -> None:
    root = tmp_path / "OneDrive"
    person_dir = root / "Ada"
    person_dir.mkdir(parents=True)
    online_photo = person_dir / "person_photo.jpg"
    online_photo.write_bytes(JPEG_BYTES)

    real_lstat = Path.lstat
    real_os_stat = os.stat
    real_os_open = os.open
    opened_paths: list[str] = []
    reparse = stat.FILE_ATTRIBUTE_REPARSE_POINT

    def patched_lstat(self: Path) -> Any:
        base = real_lstat(self)
        if self in {root, person_dir}:
            return _fake_stat(base, attrs=reparse, tag=_CLOUD_TAG)
        if self == online_photo:
            return _fake_stat(base, attrs=reparse | offline_attr, tag=_CLOUD_TAG)
        return base

    def patched_os_stat(path: Any, *args: Any, **kwargs: Any) -> Any:
        base = real_os_stat(path, *args, **kwargs)
        if not isinstance(path, int):
            raw = os.fsdecode(path)
            if raw == online_photo.name or Path(raw) == online_photo:
                return _fake_stat(base, attrs=reparse | offline_attr, tag=_CLOUD_TAG)
        return base

    def spy_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        opened_paths.append(os.fsdecode(path))
        return real_os_open(path, flags, *args, **kwargs)

    with (
        patch.object(Path, "lstat", patched_lstat),
        patch("wgsextract_cli.core.person_photo.os.stat", side_effect=patched_os_stat),
        patch("wgsextract_cli.core.person_photo.os.open", side_effect=spy_open),
    ):
        assert _detect_person_photo_windows(person_dir, ("ada",), None) is None
        assert detect_person_photo(person_dir, person_name="Ada") is None

    assert not any("person_photo.jpg" in p for p in opened_paths)

    # Hydrated fallback photo in the same cloud-backed folder IS detected and opened.
    hydrated = person_dir / "avatar.png"
    hydrated.write_bytes(PNG_BYTES)

    def patched_lstat_with_hydrated(self: Path) -> Any:
        base = real_lstat(self)
        if self in {root, person_dir}:
            return _fake_stat(base, attrs=reparse, tag=_CLOUD_TAG)
        if self == online_photo:
            return _fake_stat(base, attrs=reparse | offline_attr, tag=_CLOUD_TAG)
        if self == hydrated:
            return _fake_stat(base, attrs=reparse, tag=_CLOUD_TAG)
        return base

    opened_paths.clear()
    with (
        patch.object(Path, "lstat", patched_lstat_with_hydrated),
        patch("wgsextract_cli.core.person_photo.os.open", side_effect=spy_open),
    ):
        detected = _detect_person_photo_windows(person_dir, ("ada",), None)

    assert detected is not None
    assert detected.rel_path == "avatar.png"
    assert detected.media_type == "image/png"
    assert not any("person_photo.jpg" in p for p in opened_paths)


@pytest.mark.parametrize("offline_attr", _OFFLINE_ATTRS)
def test_2191_windows_open_person_photo_refuses_newly_dehydrated_file_before_open(
    tmp_path: Path, offline_attr: int
) -> None:
    person_dir = tmp_path / "Ada"
    person_dir.mkdir()
    photo = person_dir / "Ada.png"
    photo.write_bytes(PNG_BYTES)

    detected = detect_person_photo(person_dir, person_name="Ada")
    assert detected is not None

    real_lstat = Path.lstat
    real_os_open = os.open
    opened: list[str] = []

    def dehydrated_lstat(self: Path) -> Any:
        base = real_lstat(self)
        if self == photo:
            return _fake_stat(
                base,
                attrs=stat.FILE_ATTRIBUTE_REPARSE_POINT | offline_attr,
                tag=_CLOUD_TAG,
            )
        return base

    def spy_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        opened.append(os.fsdecode(path))
        return real_os_open(path, flags, *args, **kwargs)

    with (
        patch.object(Path, "lstat", dehydrated_lstat),
        patch("wgsextract_cli.core.person_photo.os.open", side_effect=spy_open),
        pytest.raises(PhotoChangedError),
        _open_person_photo_windows(person_dir, detected, None),
    ):
        pass

    assert opened == []


def test_2191_cloud_tagged_library_root_snapshot_and_folder_index_stay_consistent(
    tmp_path: Path,
) -> None:
    person_root = tmp_path / "Ada"
    person_root.mkdir()
    (person_root / "ada.bam").write_bytes(b"fixture")
    photo = person_root / "Ada.png"
    photo.write_bytes(PNG_BYTES)

    real_lstat = Path.lstat
    reparse = stat.FILE_ATTRIBUTE_REPARSE_POINT

    def cloud_root_lstat(self: Path) -> Any:
        base = real_lstat(self)
        if self == person_root:
            return _fake_stat(base, attrs=reparse, tag=_CLOUD_TAG)
        return base

    guard = PathGuard([person_root])
    reg = LibraryRegistry(tmp_path / "registry.json")
    try:
        with patch.object(Path, "lstat", cloud_root_lstat):
            library = reg.snapshot(
                guard, guard, include_unlisted=True, results=lambda _: ()
            )
            assert len(library["people"]) == 1
            person = library["people"][0]
            assert "avatar" in person
            assert person["avatar"]["path"] == "Ada.png"
            assert reg.resolve_person_folder(person["id"], guard) == (
                person_root,
                "Ada",
            )
    finally:
        reg.close()

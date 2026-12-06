"""Tests for PersonFolderIndex single-flight rescans, scope isolation, and eviction."""

from __future__ import annotations

import os
import stat
import threading
from pathlib import Path
from types import SimpleNamespace, TracebackType
from unittest.mock import patch

import pytest

from wgsextract_cli.server import library_registry as library_registry_mod
from wgsextract_cli.server.library import LibraryScan, scan_library
from wgsextract_cli.server.library_folder_index import (
    PersonFolderIndex,
    folder_entry_valid,
)
from wgsextract_cli.server.library_registry import LibraryRegistry
from wgsextract_cli.server.operations import PathGuard


def _make_library(root: Path, names: tuple[str, ...]) -> None:
    for name in names:
        folder = root / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{name.lower()}.bam").write_bytes(b"fixture")


class _ObservedLock:
    """Wraps a Lock to signal once a given number of callers reach acquisition."""

    def __init__(self, expected_callers: int) -> None:
        self._inner = threading.Lock()
        self._count_lock = threading.Lock()
        self._expected_callers = expected_callers
        self._attempts = 0
        self.all_arrived = threading.Event()

    def reset(self, expected_callers: int) -> None:
        with self._count_lock:
            self._expected_callers = expected_callers
            self._attempts = 0
            self.all_arrived.clear()

    def __enter__(self) -> bool:
        with self._count_lock:
            self._attempts += 1
            if self._attempts >= self._expected_callers:
                self.all_arrived.set()
        return self._inner.__enter__()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self._inner.__exit__(exc_type, exc_val, exc_tb)


def test_2191_folder_index_single_flight_coalesces_expired_and_unknown_rescans(
    tmp_path: Path,
) -> None:
    root = tmp_path / "library"
    _make_library(root, ("Ada", "Grace"))
    guard = PathGuard([root])
    initial = scan_library(guard)
    ids = {person["name"]: person["id"] for person in initial.people}

    # 1. Cold/expired cache: 5 concurrent callers share a single scan.
    index = PersonFolderIndex(ttl_seconds=30.0)
    rescan_lock = _ObservedLock(expected_callers=5)
    scan_calls = 0
    scan_lock = threading.Lock()
    scan_started = threading.Event()
    allow_finish = threading.Event()

    def slow_scan(scope: PathGuard) -> LibraryScan:
        nonlocal scan_calls
        with scan_lock:
            scan_calls += 1
        scan_started.set()
        assert allow_finish.wait(timeout=5)
        return scan_library(scope)

    results: list[tuple[Path, str] | None] = [None] * 5
    errors: list[BaseException] = []

    def worker(slot: int, person_id: str) -> None:
        try:
            results[slot] = index.resolve(person_id, guard, scan=slow_scan)
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    with patch.object(index, "_rescan_lock", rescan_lock):
        first = threading.Thread(target=worker, args=(0, ids["Ada"]))
        first.start()
        assert scan_started.wait(timeout=5)

        followers = [
            threading.Thread(
                target=worker,
                args=(slot, ids["Ada"] if slot % 2 == 0 else ids["Grace"]),
            )
            for slot in range(1, 5)
        ]
        for thread in followers:
            thread.start()
        # Followers have captured seen_generation and reached _rescan_lock.
        assert rescan_lock.all_arrived.wait(timeout=5)
        allow_finish.set()

        first.join(timeout=5)
        for thread in followers:
            thread.join(timeout=5)

        assert not errors
        assert scan_calls == 1
        assert all(result is not None for result in results)
        assert results[0] == (root / "Ada", "Ada")
        assert results[1] == (root / "Grace", "Grace")

        # 2. Unknown IDs: concurrent misses against a warm index coalesce into 1 scan.
        scan_calls = 0
        scan_started.clear()
        allow_finish.clear()
        rescan_lock.reset(expected_callers=5)
        unknown_results: list[tuple[Path, str] | None] = [
            (root, "sentinel") for _ in range(5)
        ]

        def unknown_worker(slot: int, fake_id: str) -> None:
            try:
                unknown_results[slot] = index.resolve(fake_id, guard, scan=slow_scan)
            except BaseException as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        first = threading.Thread(target=unknown_worker, args=(0, "0" * 32))
        first.start()
        assert scan_started.wait(timeout=5)

        followers = [
            threading.Thread(target=unknown_worker, args=(slot, f"{slot}" * 32))
            for slot in range(1, 5)
        ]
        for thread in followers:
            thread.start()
        assert rescan_lock.all_arrived.wait(timeout=5)
        allow_finish.set()

        first.join(timeout=5)
        for thread in followers:
            thread.join(timeout=5)

    assert not errors
    assert scan_calls == 1
    assert unknown_results == [None] * 5


def test_2191_registry_resolve_person_folder_single_flight_and_eviction(
    tmp_path: Path,
) -> None:
    root = tmp_path / "library"
    _make_library(root, ("Ada",))
    guard = PathGuard([root])
    ada_id = scan_library(guard).people[0]["id"]

    reg = LibraryRegistry(tmp_path / "registry.json")
    try:
        rescan_lock = _ObservedLock(expected_callers=3)
        scan_calls = 0
        scan_started = threading.Event()
        allow_finish = threading.Event()

        def gated_scan(scope: PathGuard) -> LibraryScan:
            nonlocal scan_calls
            scan_calls += 1
            scan_started.set()
            assert allow_finish.wait(timeout=5)
            return scan_library(scope)

        results: list[tuple[Path, str] | None] = [None] * 3

        def caller(slot: int) -> None:
            results[slot] = reg.resolve_person_folder(ada_id, guard)

        with (
            patch.object(reg._folder_index, "_rescan_lock", rescan_lock),
            patch.object(library_registry_mod, "scan_library", side_effect=gated_scan),
        ):
            t0 = threading.Thread(target=caller, args=(0,))
            t0.start()
            assert scan_started.wait(timeout=5)
            t1 = threading.Thread(target=caller, args=(1,))
            t2 = threading.Thread(target=caller, args=(2,))
            t1.start()
            t2.start()
            assert rescan_lock.all_arrived.wait(timeout=5)
            allow_finish.set()
            for t in (t0, t1, t2):
                t.join(timeout=5)

        assert scan_calls == 1
        assert results == [(root / "Ada", "Ada")] * 3
    finally:
        reg.close()


def _fake_stat(
    base: os.stat_result, *, attrs: int = 0, tag: int = 0
) -> SimpleNamespace:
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


@pytest.mark.parametrize("cloud_tag", [0x9000001A, 0x80000021])
def test_2191_folder_index_allows_cloud_tagged_person_folder_root(
    tmp_path: Path, cloud_tag: int
) -> None:
    person_root = tmp_path / "Ada"
    person_root.mkdir()
    (person_root / "ada.bam").write_bytes(b"fixture")
    guard = PathGuard([person_root])
    scanned = scan_library(guard)
    assert len(scanned.people) == 1
    ada_id = scanned.people[0]["id"]

    real_lstat = Path.lstat
    reparse = stat.FILE_ATTRIBUTE_REPARSE_POINT

    def patched_lstat(self: Path) -> object:
        base = real_lstat(self)
        if self == person_root:
            return _fake_stat(base, attrs=reparse, tag=cloud_tag)
        return base

    index = PersonFolderIndex(ttl_seconds=30.0)
    with patch.object(Path, "lstat", patched_lstat):
        recorded = index.record(guard, scanned)
        assert ada_id in recorded
        assert folder_entry_valid(recorded[ada_id], guard) is True
        resolved = index.resolve(ada_id, guard, scan=lambda _: scanned)
        assert resolved == (person_root, "Ada")


@pytest.mark.parametrize("link_tag", [0xA000000C, 0xA0000003, 0xA0000019, 0])
def test_2191_folder_index_blocks_name_surrogate_and_zero_reparse_tags(
    tmp_path: Path, link_tag: int
) -> None:
    person_root = tmp_path / "Ada"
    person_root.mkdir()
    (person_root / "ada.bam").write_bytes(b"fixture")
    guard = PathGuard([person_root])
    scanned = scan_library(guard)
    ada_id = scanned.people[0]["id"]

    # Record cleanly first so we can verify both record() and folder_entry_valid().
    index = PersonFolderIndex(ttl_seconds=30.0)
    clean_entries = index.record(guard, scanned)
    assert ada_id in clean_entries

    real_lstat = Path.lstat
    reparse = stat.FILE_ATTRIBUTE_REPARSE_POINT

    def patched_lstat(self: Path) -> object:
        base = real_lstat(self)
        if self == person_root:
            return _fake_stat(base, attrs=reparse, tag=link_tag)
        return base

    with patch.object(Path, "lstat", patched_lstat):
        assert folder_entry_valid(clean_entries[ada_id], guard) is False
        assert index.record(guard, scanned) == {}
        assert index.resolve(ada_id, guard, scan=lambda _: scanned) is None

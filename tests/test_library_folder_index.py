"""Tests for PersonFolderIndex single-flight rescans, scope isolation, and eviction."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from unittest.mock import patch

from wgsextract_cli.server import library_registry as library_registry_mod
from wgsextract_cli.server.library import LibraryScan, scan_library
from wgsextract_cli.server.library_folder_index import PersonFolderIndex
from wgsextract_cli.server.library_registry import LibraryRegistry
from wgsextract_cli.server.operations import PathGuard


def _make_library(root: Path, names: tuple[str, ...]) -> None:
    for name in names:
        folder = root / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{name.lower()}.bam").write_bytes(b"fixture")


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
    followers_ready = [threading.Event() for _ in range(4)]

    def worker(slot: int, person_id: str) -> None:
        try:
            if slot > 0:
                followers_ready[slot - 1].set()
            results[slot] = index.resolve(person_id, guard, scan=slow_scan)
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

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
    for ready in followers_ready:
        assert ready.wait(timeout=5)
    time.sleep(0.05)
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
    unknown_results: list[tuple[Path, str] | None] = [
        (root, "sentinel") for _ in range(5)
    ]
    followers_ready = [threading.Event() for _ in range(4)]

    def unknown_worker(slot: int, fake_id: str) -> None:
        try:
            if slot > 0:
                followers_ready[slot - 1].set()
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
    for ready in followers_ready:
        assert ready.wait(timeout=5)
    time.sleep(0.05)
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
        ready_events = [threading.Event(), threading.Event()]

        def caller(slot: int) -> None:
            if slot > 0:
                ready_events[slot - 1].set()
            results[slot] = reg.resolve_person_folder(ada_id, guard)

        with patch.object(library_registry_mod, "scan_library", side_effect=gated_scan):
            t0 = threading.Thread(target=caller, args=(0,))
            t0.start()
            assert scan_started.wait(timeout=5)
            t1 = threading.Thread(target=caller, args=(1,))
            t2 = threading.Thread(target=caller, args=(2,))
            t1.start()
            t2.start()
            assert ready_events[0].wait(timeout=5)
            assert ready_events[1].wait(timeout=5)
            time.sleep(0.05)
            allow_finish.set()
            for t in (t0, t1, t2):
                t.join(timeout=5)

        assert scan_calls == 1
        assert results == [(root / "Ada", "Ada")] * 3
    finally:
        reg.close()

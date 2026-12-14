"""Deterministic thread-interleaving race tests for working_copies (#2294)."""

from __future__ import annotations

import hashlib
import json
import sys
import time
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from tests.disk_volumes import GIB, Volumes, fake_mountinfo
from tests.interleaving_harness import (
    Outcome,
    ScenarioSpec,
    Scheduler,
    explore_schedules,
)
from wgsextract_cli.core import working_copies
from wgsextract_cli.core.settings_schema import StorageSettings

if sys.platform != "win32":
    import fcntl


def _make_sample(directory: Path, name: str, payload: bytes) -> tuple[Path, Path]:
    bam = directory / f"{name}.bam"
    bai = directory / f"{name}.bai"
    bam.write_bytes(payload)
    bai.write_bytes(b"index-" + name.encode("ascii"))
    return bam, bai


def _bundle_key(files: tuple[Path, ...]) -> str:
    document = {
        "files": [asdict(working_copies.Identity.of(path)) for path in files],
        "source": str(files[0]),
    }
    encoded = json.dumps(document, ensure_ascii=True, sort_keys=True).encode()
    return hashlib.sha256(encoded).hexdigest()


def _hook_flock_unblock(patch: pytest.MonkeyPatch, scheduler: Scheduler) -> None:
    if sys.platform == "win32":
        return
    real_flock = fcntl.flock

    def hooked_flock(fd: int, operation: int) -> None:
        real_flock(fd, operation)
        if operation == fcntl.LOCK_UN and scheduler.is_tracked():
            scheduler.unblock()

    patch.setattr(fcntl, "flock", hooked_flock)


def _setup_volumes(patch: pytest.MonkeyPatch, root: Path) -> tuple[Path, Path, Path]:
    archive = root / "archive"
    ssd = root / "ssd"
    app_data = root / "appdata"
    archive.mkdir()
    ssd.mkdir()
    app_data.mkdir()
    volumes = Volumes(patch)
    fake_mountinfo(patch)
    volumes.free.update({archive: 100, ssd: 100})
    patch.setattr(working_copies, "app_data_root", lambda: app_data)
    patch.setattr(
        working_copies,
        "drive_speed",
        lambda path: "fast" if Path(path).is_relative_to(ssd) else "slow",
    )
    return archive, ssd, app_data


def test_2294_first_working_copy_creation_racing_inventory_and_remove(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exhaustively interleave first-time cache creation (between mkdir of
    cache.root and writing .wgse-cache, and before publishing the first
    bundle) with concurrent inventory() and remove() calls: across every
    schedule, neither reader nor remover crashes with FileNotFoundError."""
    archive_root, ssd_root, _ = _setup_volumes(monkeypatch, tmp_path)
    run_index = 0

    def scenario(scheduler: Scheduler) -> ScenarioSpec:
        nonlocal run_index
        run_index += 1
        archive = archive_root / f"init-{run_index}"
        ssd = ssd_root / f"init-{run_index}"
        archive.mkdir()
        ssd.mkdir()

        patch = pytest.MonkeyPatch()
        files = _make_sample(archive, "first", b"A" * 2048)
        key = _bundle_key(files)
        policy = StorageSettings(working_copies="always", working_copy_max_size=1.0)
        cache = working_copies.WorkingCopyCache(ssd, policy)

        real_mkdir = Path.mkdir
        real_rename = Path.rename
        real_sleep = time.sleep
        created_root = False
        renamed_partial = False

        def hooked_mkdir(
            self: Path,
            mode: int = 0o777,
            parents: bool = False,
            exist_ok: bool = False,
        ) -> None:
            nonlocal created_root
            real_mkdir(self, mode=mode, parents=parents, exist_ok=exist_ok)
            if (
                scheduler.current_op() == "creator"
                and self == cache.root
                and not created_root
            ):
                created_root = True
                scheduler.hold("creator:root_created")

        def hooked_rename(self: Path, target: Any) -> Path:
            nonlocal renamed_partial
            if (
                scheduler.current_op() == "creator"
                and self.name.endswith(".partial")
                and not renamed_partial
            ):
                renamed_partial = True
                scheduler.hold("creator:before_publish")
            return real_rename(self, target)

        def hooked_sleep(seconds: float) -> None:
            op = scheduler.current_op()
            if op is not None:
                scheduler.yield_blocked(f"{op}:wait_lock")
                return
            real_sleep(seconds)

        patch.setattr(Path, "mkdir", hooked_mkdir)
        patch.setattr(Path, "rename", hooked_rename)
        patch.setattr(time, "sleep", hooked_sleep)
        _hook_flock_unblock(patch, scheduler)

        observed_payload: list[bytes] = []

        def run_creator() -> Path | None:
            with ExitStack() as stack:
                staged = cache.acquire(stack, files, 0, allow_create=True)
                assert staged is not None
                observed_payload.append(staged.read_bytes())
                return staged

        def check(outcomes: dict[str, Outcome], _trace: list[str]) -> None:
            for name, out in outcomes.items():
                assert out.status == "returned", f"{name} raised {out.error!r}"
            assert observed_payload == [b"A" * 2048]
            assert outcomes["remover"].value in {"missing", "busy", "removed"}
            assert isinstance(outcomes["reader"].value, list)
            assert not any(
                item.name.endswith(".partial") for item in cache.root.iterdir()
            )

        return ScenarioSpec(
            operations={
                "creator": run_creator,
                "reader": cache.inventory,
                "remover": lambda: cache.remove(key),
            },
            check=check,
            cleanup=patch.undo,
        )

    explored = explore_schedules(scenario, max_schedules=100)
    assert explored >= 12


def test_2294_working_copy_reuse_racing_explicit_remove_and_size_cap_eviction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exhaustively interleave a reuse acquire, an explicit cache.remove(), and
    an incoming acquire that needs LRU eviction under a 1-bundle size cap: an
    active pinned lease is never removed or evicted out from under its reader."""
    archive_root, ssd_root, _ = _setup_volumes(monkeypatch, tmp_path)
    run_index = 0
    saw_busy = False
    saw_refused = False
    saw_evicted = False

    def scenario(scheduler: Scheduler) -> ScenarioSpec:
        nonlocal run_index
        run_index += 1
        archive = archive_root / f"evict-{run_index}"
        ssd = ssd_root / f"evict-{run_index}"
        archive.mkdir()
        ssd.mkdir()

        patch = pytest.MonkeyPatch()
        files_a = _make_sample(archive, "alpha", b"A" * 4096)
        files_b = _make_sample(archive, "beta", b"B" * 4096)
        size_a = sum(path.stat().st_size for path in files_a)
        key_a = _bundle_key(files_a)

        # Cap holds only one bundle, so admitting beta must evict idle alpha.
        policy = StorageSettings(
            working_copies="always",
            working_copy_max_size=(size_a + 16) / GIB,
        )
        cache = working_copies.WorkingCopyCache(ssd, policy)
        with ExitStack() as seed:
            seeded = cache.acquire(seed, files_a, 0, allow_create=True)
            assert seeded is not None

        real_rename = Path.rename
        real_sleep = time.sleep
        evictor_paused = False

        def hooked_rename(self: Path, target: Any) -> Path:
            nonlocal evictor_paused
            if (
                scheduler.current_op() == "evictor"
                and self.name.endswith(".partial")
                and not evictor_paused
            ):
                evictor_paused = True
                scheduler.hold("evictor:before_publish")
            return real_rename(self, target)

        def hooked_sleep(seconds: float) -> None:
            op = scheduler.current_op()
            if op is not None:
                scheduler.yield_blocked(f"{op}:wait_lock")
                return
            real_sleep(seconds)

        patch.setattr(Path, "rename", hooked_rename)
        patch.setattr(time, "sleep", hooked_sleep)
        _hook_flock_unblock(patch, scheduler)

        lease_active = False
        removed_during_lease = False
        evicted_during_lease = False
        reuser_bytes: list[bytes] = []

        def run_reuser() -> Path | None:
            nonlocal lease_active
            with ExitStack() as stack:
                staged = cache.acquire(stack, files_a, 0, allow_create=False)
                if staged is None:
                    return None
                lease_active = True
                try:
                    scheduler.hold("reuser:holding_lease")
                    reuser_bytes.append(staged.read_bytes())
                finally:
                    lease_active = False
                return staged

        def run_remover() -> str:
            nonlocal removed_during_lease
            result = cache.remove(key_a)
            if result == "removed" and lease_active:
                removed_during_lease = True
            return result

        def run_evictor() -> Path | None:
            nonlocal evicted_during_lease
            with ExitStack() as stack:
                staged = cache.acquire(stack, files_b, 0, allow_create=True)
                if staged is not None and lease_active:
                    evicted_during_lease = True
                return staged

        def check(outcomes: dict[str, Outcome], _trace: list[str]) -> None:
            nonlocal saw_busy, saw_refused, saw_evicted
            assert outcomes["reuser"].status == "returned", outcomes["reuser"].error
            assert outcomes["remover"].status == "returned", outcomes["remover"].error
            assert not removed_during_lease
            assert not evicted_during_lease

            if outcomes["reuser"].value is not None:
                assert reuser_bytes == [b"A" * 4096]
            if outcomes["remover"].value == "busy":
                saw_busy = True

            evict_out = outcomes["evictor"]
            if evict_out.status == "raised":
                assert type(evict_out.error).__name__ == "_AdmissionRefused"
                saw_refused = True
            else:
                assert evict_out.value is not None
                saw_evicted = True

            # Archive inputs are never modified or deleted.
            assert files_a[0].read_bytes() == b"A" * 4096
            assert files_b[0].read_bytes() == b"B" * 4096
            assert not any(
                item.name.endswith(".partial") for item in cache.root.iterdir()
            )

        return ScenarioSpec(
            operations={
                "reuser": run_reuser,
                "remover": run_remover,
                "evictor": run_evictor,
            },
            check=check,
            cleanup=patch.undo,
        )

    explored = explore_schedules(scenario, max_schedules=100)
    assert explored >= 12
    assert saw_busy
    assert saw_refused
    assert saw_evicted


def test_2294_two_concurrent_creators_and_remover_on_uncached_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exhaustively interleave two creators racing to stage the same uncached
    bundle and a concurrent remove(): pausing creator_a during copy (outside
    the cache lock) lets creator_b genuinely observe the in-flight partial,
    wait, and reuse the single published copy, while remove() never deletes an
    in-flight or actively leased bundle."""
    archive_root, ssd_root, _ = _setup_volumes(monkeypatch, tmp_path)
    run_index = 0
    saw_observed_in_flight_partial = False

    def scenario(scheduler: Scheduler) -> ScenarioSpec:
        nonlocal run_index
        run_index += 1
        archive = archive_root / f"same-{run_index}"
        ssd = ssd_root / f"same-{run_index}"
        archive.mkdir()
        ssd.mkdir()

        patch = pytest.MonkeyPatch()
        files = _make_sample(archive, "shared", b"S" * 4096)
        key = _bundle_key(files)
        policy = StorageSettings(working_copies="always", working_copy_max_size=1.0)
        cache = working_copies.WorkingCopyCache(ssd, policy)

        real_mkdir = Path.mkdir
        real_rename = Path.rename
        real_sleep = time.sleep
        a_paused_copy = False
        copy_runs = 0
        b_observed_partial = False

        def hooked_mkdir(
            self: Path,
            mode: int = 0o777,
            parents: bool = False,
            exist_ok: bool = False,
        ) -> None:
            nonlocal a_paused_copy, copy_runs
            real_mkdir(self, mode=mode, parents=parents, exist_ok=exist_ok)
            op = scheduler.current_op()
            if (
                op in ("creator_a", "creator_b")
                and self.name == "data"
                and self.parent.name.endswith(".partial")
            ):
                copy_runs += 1
                if op == "creator_a" and not a_paused_copy:
                    a_paused_copy = True
                    # Pause outside _admission/_locked while partial is in flight.
                    scheduler.hold("creator_a:copying")

        def hooked_rename(self: Path, target: Any) -> Path:
            result = real_rename(self, target)
            if scheduler.is_tracked() and self.name.endswith(".partial"):
                scheduler.unblock()
            return result

        def hooked_sleep(seconds: float) -> None:
            nonlocal b_observed_partial
            op = scheduler.current_op()
            if op is not None:
                if op == "creator_b" and seconds >= 0.1:
                    b_observed_partial = True
                scheduler.yield_blocked(f"{op}:wait_partial")
                return
            real_sleep(seconds)

        patch.setattr(Path, "mkdir", hooked_mkdir)
        patch.setattr(Path, "rename", hooked_rename)
        patch.setattr(time, "sleep", hooked_sleep)

        active_leases = 0
        removed_while_active = False
        read_back: dict[str, bytes] = {}

        def run_creator(name: str, *, hold_lease: bool) -> Path:
            nonlocal active_leases
            with ExitStack() as stack:
                staged = cache.acquire(stack, files, 0, allow_create=True)
                assert staged is not None
                active_leases += 1
                try:
                    if hold_lease:
                        scheduler.hold(f"{name}:holding")
                    read_back[name] = staged.read_bytes()
                finally:
                    active_leases -= 1
                return staged

        def run_remover() -> str:
            nonlocal removed_while_active
            result = cache.remove(key)
            if result == "removed" and active_leases > 0:
                removed_while_active = True
            return result

        def check(outcomes: dict[str, Outcome], _trace: list[str]) -> None:
            nonlocal saw_observed_in_flight_partial
            for name, out in outcomes.items():
                assert out.status == "returned", f"{name} raised {out.error!r}"
            assert outcomes["creator_a"].value == outcomes["creator_b"].value
            assert read_back == {"creator_a": b"S" * 4096, "creator_b": b"S" * 4096}
            assert not removed_while_active
            assert outcomes["remover"].value in {"missing", "busy", "removed"}
            if outcomes["remover"].value != "removed":
                assert copy_runs == 1, (
                    f"second creator copied despite bundle remaining cached "
                    f"(copy_runs={copy_runs})"
                )
                if b_observed_partial:
                    saw_observed_in_flight_partial = True
            assert not any(
                item.name.endswith(".partial") for item in cache.root.iterdir()
            )

        return ScenarioSpec(
            operations={
                "creator_a": lambda: run_creator("creator_a", hold_lease=True),
                "creator_b": lambda: run_creator("creator_b", hold_lease=False),
                "remover": run_remover,
            },
            check=check,
            cleanup=patch.undo,
        )

    explored = explore_schedules(scenario, max_schedules=100)
    assert explored >= 12
    assert saw_observed_in_flight_partial

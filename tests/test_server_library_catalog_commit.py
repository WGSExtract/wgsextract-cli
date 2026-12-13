"""When a server catalog save counts as committed (#2275): the lock is taken
in the folder the save opened, an error after the catalog is replaced never
undoes what depends on it, a library.json change counts only once written
while a person whose catalogs all saved counts as applied, and an import
keeps library.json's origin marks. A file one saved catalog changed counts
as applied even when another of its catalogs failed to save (#2333)."""

from __future__ import annotations

import errno
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from tests.server_helpers import _serve
from tests.test_server_library import _choice, _inventory
from tests.test_server_library_deletion_safety_edges import (
    _by_name,
    _lab_entry,
    _make_file,
    _people_by_name,
    _refused_deletion,
    _vcf,
)
from wgsextract_cli.core import genome_library
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.genome_library import GENOME_CONFIG_NAME, GenomeConfigChanged
from wgsextract_cli.core.mygenomes.catalog import create_entry, load_entry
from wgsextract_cli.core.mygenomes.files import Origin
from wgsextract_cli.core.mygenomes.plan import add_files, catalog_file, set_origin
from wgsextract_cli.server import library_catalog_io
from wgsextract_cli.server import library_registry as server_registry
from wgsextract_cli.server.library import file_stamp
from wgsextract_cli.server.library_catalog_io import prepare_catalog_save, save_catalog
from wgsextract_cli.server.library_catalog_sync import prepare_mygenomes_origins
from wgsextract_cli.server.operations import PathGuard, RequestError

_CATALOG_LOCK = f".{GENOME_CONFIG_NAME}.lock"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX directory descriptors")
def test_2275_a_catalog_save_locks_the_folder_it_opened_not_its_old_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))
    alice, alice_bam = _lab_entry("Alice", "alice.bam", mg_root)
    prepared = prepare_mygenomes_origins(
        alice.folder, PathGuard([mg_root]), [(alice_bam, "generated")]
    )
    assert prepared is not None
    moved = mg_root / "Alice-moved"
    outside = tmp_path / "outside" / "deep"
    real_fsync = os.fsync
    real_replace = os.replace
    locked_where: list[bool] = []

    def stage_then_relink(descriptor: int) -> None:
        real_fsync(descriptor)
        if not moved.exists():
            # Once staged, the person folder moves and its old path leads out.
            alice.folder.rename(moved)
            alice.folder.symlink_to(outside, target_is_directory=True)

    def recording_replace(source: Any, target: Any, **kwargs: Any) -> None:
        if Path(target).name == GENOME_CONFIG_NAME:
            locked_where.append((moved / _CATALOG_LOCK).is_file())
        real_replace(source, target, **kwargs)

    monkeypatch.setattr(os, "fsync", stage_then_relink)
    monkeypatch.setattr(os, "replace", recording_replace)
    save_catalog(prepared)

    assert locked_where == [True]
    assert not (tmp_path / "outside").exists()
    record = load_entry(moved, alice.id).find(moved / alice_bam.name)
    assert record is not None and record.origin == "generated"
    assert sorted(p.name for p in moved.iterdir()) == [
        "alice.bam",
        GENOME_CONFIG_NAME,
    ]


def test_2275_a_server_catalog_save_that_lost_its_lock_never_publishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))
    alice, alice_bam = _lab_entry("Alice", "alice.bam", mg_root)
    before = alice.config_path.read_bytes()
    prepared = prepare_mygenomes_origins(
        alice.folder, PathGuard([mg_root]), [(alice_bam, "generated")]
    )
    assert prepared is not None
    lock = alice.folder / _CATALOG_LOCK
    taken_over = json.dumps({"pid": 4242, "host": "another-computer", "token": "x"})
    real_stamp = library_catalog_io.file_stamp

    def lock_taken_over(info: os.stat_result) -> tuple[int, ...]:
        if lock.exists():
            # Deleted by hand while this save held it, then taken by another.
            lock.unlink()
            lock.write_text(taken_over, encoding="utf-8")
        return real_stamp(info)

    monkeypatch.setattr(library_catalog_io, "file_stamp", lock_taken_over)
    with pytest.raises(RequestError) as raised:
        save_catalog(prepared)

    assert raised.value.code == "conflict"
    assert "Lost the lock" in str(raised.value)
    assert alice.config_path.read_bytes() == before
    assert lock.read_text(encoding="utf-8") == taken_over
    assert sorted(p.name for p in alice.folder.iterdir()) == [
        _CATALOG_LOCK,
        "alice.bam",
        GENOME_CONFIG_NAME,
    ]


def test_2275_unlist_keeps_its_registry_when_only_the_lock_removal_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))
    alice, varqc = _lab_entry("Alice", "sample_VarQC.vcf.gz", mg_root)
    bob, _ = _lab_entry("Bob", "bob.bam", mg_root)
    # Bob's catalog calls Alice's lab file generated.
    add_files(bob, [catalog_file(varqc, mg_root, origin="generated")])
    bob.save()
    real_unlink = os.unlink
    refused: list[str] = []

    def refuse_first_catalog_unlock(path: Any, *args: Any, **kwargs: Any) -> None:
        if Path(path).name == _CATALOG_LOCK and not refused:
            refused.append(str(path))
            raise OSError(errno.EACCES, "Permission denied", str(path))
        real_unlink(path, *args, **kwargs)

    with _serve(
        tmp_path / "state", [mg_root], browse_roots=[mg_root], allow_destructive=True
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        file_id = _by_name(_people_by_name(inv)["Alice"])["sample_VarQC.vcf.gz"]["id"]
        with monkeypatch.context() as mp:
            mp.setattr(os, "unlink", refuse_first_catalog_unlock)
            status, unlisted = client.request(
                "POST",
                "/library/files/visibility",
                {
                    "version": inv["version"],
                    "confirmed": True,
                    "listed": False,
                    "file_ids": [file_id],
                },
            )
        assert status == 200, unlisted
        assert refused
        assert load_entry(alice.folder, alice.id).is_excluded(varqc)

        # Alice's lab record is gone, so only the unlisting keeps Bob's
        # "generated" from making it deletable.
        after = _inventory(client, including_unlisted=True)
        assert [item["id"] for item in after["unlisted"]] == [file_id]
        for person in after["people"]:
            assert _refused_deletion(client, person, file_id) == "not_found"

        # The lock left behind doesn't block the next save.
        status, restored = client.request(
            "POST",
            "/library/files/visibility",
            {
                "version": after["version"],
                "confirmed": True,
                "listed": True,
                "file_ids": [file_id],
            },
        )
        assert status == 200, restored
    record = load_entry(alice.folder, alice.id).find(varqc)
    assert record is not None and record.origin == "lab"
    assert not (alice.folder / _CATALOG_LOCK).exists()


def test_2275_origin_change_reports_no_registry_only_file_whose_write_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    intake = tmp_path / "intake"
    _vcf(intake / "Jane" / "listed_only.vcf")
    source = create_entry("Source", "genome", intake)
    catalogued = _vcf(source.folder / "catalogued.vcf")
    add_files(source, [catalog_file(catalogued, intake, origin="lab")])
    source.save()
    source_before = source.config_path.read_bytes()
    real_replace = os.replace

    def failing_catalog_replace(src: Any, dst: Any, **kwargs: Any) -> None:
        if Path(dst).name == GENOME_CONFIG_NAME:
            raise OSError(errno.ENOSPC, "No space left on device")
        real_replace(src, dst, **kwargs)

    def failing_registry_write(path: Path, data: bytes) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    with _serve(tmp_path / "state", [intake], browse_roots=[intake]) as client:
        inv = _inventory(client, including_unlisted=True)
        jane_id = _people_by_name(inv)["Jane"]["id"]
        _, listing = client.request("GET", "/browse")
        root_id = listing["entries"][0]["root"]
        # Jane gets a file Source's catalog records; only library.json
        # records her own file.
        status, moved = client.request(
            "POST",
            "/library/register",
            {
                **_choice(client, root_id, "Source/catalogued.vcf"),
                "person_id": jane_id,
                "version": inv["version"],
            },
        )
        assert status == 200, moved
        inv = _inventory(client, including_unlisted=True)
        jane = _by_name(_people_by_name(inv)["Jane"])
        assert sorted(jane) == ["catalogued.vcf", "listed_only.vcf"]

        with monkeypatch.context() as mp:
            mp.setattr(os, "replace", failing_catalog_replace)
            mp.setattr(server_registry, "atomic_write", failing_registry_write)
            status, failed = client.request(
                "POST",
                "/library/files/origin",
                {
                    "version": inv["version"],
                    "file_ids": [item["id"] for item in jane.values()],
                    "origin": "generated",
                },
            )
        assert (status, failed["error"]["code"]) == (500, "registry_save_failed")
        assert "Applied" not in failed["error"]["message"]

        after = _by_name(_people_by_name(_inventory(client))["Jane"])
        assert {name: item["origin"] for name, item in after.items()} == {
            "catalogued.vcf": "lab",
            "listed_only.vcf": "lab",
        }
    assert source.config_path.read_bytes() == source_before


@pytest.mark.parametrize(
    ("people", "applied", "not_applied"),
    [(("Alice", "Bob"), "Alice", "Bob"), (("Alice",), "Alice", "none")],
    ids=["two-people", "one-person"],
)
def test_2275_origin_change_reports_a_person_whose_catalogs_all_saved_as_applied(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    people: tuple[str, ...],
    applied: str,
    not_applied: str,
) -> None:
    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))
    entries = {
        name: _lab_entry(name, f"{name.lower()}.bam", mg_root) for name in people
    }

    def failing_registry_write(path: Path, data: bytes) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    with _serve(
        tmp_path / "state", [mg_root], browse_roots=[mg_root], allow_destructive=True
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        by_person = _people_by_name(inv)
        file_ids = [
            _by_name(by_person[name])[f"{name.lower()}.bam"]["id"] for name in people
        ]
        with monkeypatch.context() as mp:
            mp.setattr(server_registry, "atomic_write", failing_registry_write)
            status, failed = client.request(
                "POST",
                "/library/files/origin",
                {
                    "version": inv["version"],
                    "file_ids": file_ids,
                    "origin": "generated",
                },
            )
        assert (status, failed["error"]["code"]) == (500, "registry_save_failed")
        message = failed["error"]["message"]
        assert f"Applied: {applied}. Not applied: {not_applied}." in message

        after = _people_by_name(_inventory(client))
        assert _by_name(after["Alice"])["alice.bam"]["origin"] == "generated"
    alice, alice_bam = entries["Alice"]
    record = load_entry(alice.folder, alice.id).find(alice_bam)
    assert record is not None and record.origin == "generated"


def test_2275_import_keeps_a_registry_lab_mark_for_a_file_sent_without_origin(
    tmp_path: Path,
) -> None:
    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    intake = tmp_path / "intake"
    varqc = _make_file(intake / "Jane" / "sample_VarQC.vcf", b"lab-vcf")

    with _serve(
        tmp_path / "state",
        [intake],
        browse_roots=[intake],
        mygenomes_root=mg_root,
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        [listed] = _by_name(_people_by_name(inv)["Jane"]).values()
        assert listed["origin"] == "generated"
        status, marked = client.request(
            "POST",
            "/library/files/origin",
            {"version": inv["version"], "file_ids": [listed["id"]], "origin": "lab"},
        )
        assert status == 200, marked

        status, scanned = client.request(
            "POST", "/library/scan", {"path": str(intake / "Jane")}
        )
        assert status == 200, scanned
        # An older client sends no origin for the file.
        for item in scanned["entries"]:
            for proposed in item["files"]:
                proposed["origin"] = ""
        status, imported = client.request(
            "POST",
            "/library/import",
            {"version": _inventory(client)["version"], "plan": scanned},
        )
        assert status == 200, imported

    [entry_id] = [item["id"] for item in imported["imported"]]
    record = load_entry(mg_root / entry_id, entry_id).find(varqc)
    assert record is not None and record.origin == "lab"


@pytest.mark.parametrize(
    ("alice_before", "origin"),
    [("lab", "generated"), ("generated", "lab")],
    ids=["to-generated", "to-lab"],
)
def test_2333_origin_change_reports_a_shared_file_a_saved_catalog_changed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    alice_before: Origin,
    origin: Origin,
) -> None:
    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))
    alice, varqc = _lab_entry("Alice", "sample_VarQC.vcf.gz", mg_root)
    set_origin(alice, varqc, alice_before, mg_root)
    alice.save()
    bob, _ = _lab_entry("Bob", "bob.bam", mg_root)
    # Bob's catalog calls Alice's file generated.
    add_files(bob, [catalog_file(varqc, mg_root, origin="generated")])
    bob.save()
    real_replace = os.replace

    def catalog_save_fails(failing: int) -> Any:
        saves = 0

        def replace(src: Any, dst: Any, **kwargs: Any) -> None:
            nonlocal saves
            if Path(dst).name == GENOME_CONFIG_NAME:
                saves += 1
                if saves == failing:
                    raise OSError(errno.ENOSPC, "No space left on device")
            real_replace(src, dst, **kwargs)

        return replace

    def change_origin(client: Any, file_ids: list[str], failing: int) -> str:
        with monkeypatch.context() as mp:
            mp.setattr(os, "replace", catalog_save_fails(failing))
            status, failed = client.request(
                "POST",
                "/library/files/origin",
                {
                    "version": _inventory(client)["version"],
                    "file_ids": file_ids,
                    "origin": origin,
                },
            )
        assert (status, failed["error"]["code"]) == (500, "catalog_save_failed")
        return str(failed["error"]["message"])

    def origins(client: Any) -> dict[str, str]:
        people = _people_by_name(_inventory(client, including_unlisted=True))
        alice_files = _by_name(people["Alice"])
        return {
            "sample_VarQC.vcf.gz": alice_files["sample_VarQC.vcf.gz"]["origin"],
            "bob.bam": _by_name(people["Bob"])["bob.bam"]["origin"],
        }

    with _serve(
        tmp_path / "state", [mg_root], browse_roots=[mg_root], allow_destructive=True
    ) as client:
        people = _people_by_name(_inventory(client, including_unlisted=True))
        file_ids = [
            _by_name(people["Alice"])["sample_VarQC.vcf.gz"]["id"],
            _by_name(people["Bob"])["bob.bam"]["id"],
        ]
        assert origins(client) == {
            "sample_VarQC.vcf.gz": alice_before,
            "bob.bam": "lab",
        }

        # Nothing saved, so nothing is reported as applied.
        message = change_origin(client, file_ids, failing=1)
        assert "Applied: none. Not applied: Alice, Bob." in message
        assert origins(client)["sample_VarQC.vcf.gz"] == alice_before

        # Alice's catalog saves and Bob's fails: Alice's record now decides
        # the shared file, so its origin changed.
        message = change_origin(client, file_ids, failing=2)
        assert "Applied: Alice. Not applied: Bob." in message
        assert origins(client) == {"sample_VarQC.vcf.gz": origin, "bob.bam": "lab"}
    alice_record = load_entry(alice.folder, alice.id).find(varqc)
    assert alice_record is not None and alice_record.origin == origin
    bob_record = load_entry(bob.folder, bob.id).find(varqc)
    assert bob_record is not None and bob_record.origin == "generated"


@pytest.mark.parametrize("winner", ["cli", "server"])
def test_2294_concurrent_cli_and_server_catalog_saves_serialize_and_reject_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, winner: str
) -> None:
    """CLI Entry.save() and server save_catalog() share .genome-config.toml.lock
    and load-time stamp checks: whichever acquires the lock first commits, and
    the contending writer fails with its conflict error without clobbering."""
    mg_root = tmp_path / "mygenomes"
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))
    alice = create_entry("Alice", "genome", mg_root)
    guard = PathGuard([mg_root])

    cli_entry = load_entry(alice.folder, alice.id)
    server_entry = load_entry(alice.folder, alice.id)
    server_stamp = file_stamp(alice.config_path.lstat())
    cli_entry.note = "cli-win"
    server_entry.note = "server-win"
    prepared = prepare_catalog_save(
        server_entry,
        guard,
        allow_missing=False,
        expected_stamp=server_stamp,
        check_stamp=True,
    )

    winner_at_replace = threading.Event()
    loser_contended = threading.Event()
    release_winner = threading.Event()
    loser_tid: list[int] = []
    real_replace = os.replace
    real_sleep = time.sleep

    def hold_first_catalog_replace(src: Any, dst: Any, **kwargs: Any) -> None:
        if Path(dst).name == GENOME_CONFIG_NAME and not winner_at_replace.is_set():
            winner_at_replace.set()
            assert release_winner.wait(5)
        real_replace(src, dst, **kwargs)

    def watch_lock_wait(seconds: float) -> None:
        if (
            loser_tid
            and threading.get_ident() == loser_tid[0]
            and winner_at_replace.is_set()
        ):
            loser_contended.set()
            assert release_winner.wait(5)
            return
        real_sleep(seconds)

    monkeypatch.setattr(os, "replace", hold_first_catalog_replace)
    monkeypatch.setattr(time, "sleep", watch_lock_wait)

    errors: dict[str, BaseException] = {}

    def run_cli() -> None:
        if winner != "cli":
            loser_tid.append(threading.get_ident())
        try:
            cli_entry.save()
        except BaseException as error:  # noqa: BLE001 - asserted below
            errors["cli"] = error

    def run_server() -> None:
        if winner != "server":
            loser_tid.append(threading.get_ident())
        try:
            save_catalog(prepared)
        except BaseException as error:  # noqa: BLE001 - asserted below
            errors["server"] = error

    first_fn, second_fn = (
        (run_cli, run_server) if winner == "cli" else (run_server, run_cli)
    )
    first_thread = threading.Thread(target=first_fn)
    second_thread = threading.Thread(target=second_fn)
    try:
        first_thread.start()
        assert winner_at_replace.wait(5)
        second_thread.start()
        assert loser_contended.wait(5)
        assert second_thread.is_alive()
        release_winner.set()
        first_thread.join(5)
        second_thread.join(5)
    finally:
        release_winner.set()
        if first_thread.is_alive():
            first_thread.join(5)
        if second_thread.is_alive():
            second_thread.join(5)

    assert winner not in errors
    if winner == "cli":
        loser_error = errors.get("server")
        assert isinstance(loser_error, RequestError)
        assert (loser_error.status, loser_error.code) == (409, "library_changed")
        assert load_entry(alice.folder, alice.id).note == "cli-win"
    else:
        assert isinstance(errors.get("cli"), GenomeConfigChanged)
        assert load_entry(alice.folder, alice.id).note == "server-win"
    assert [p.name for p in alice.folder.iterdir()] == [GENOME_CONFIG_NAME]


def test_2294_two_concurrent_server_catalog_saves_serialize_at_lock_barrier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two server catalog saves prepared from the same stamp race at lock
    creation via a barrier: exactly one commits and the other fails with 409."""
    mg_root = tmp_path / "mygenomes"
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))
    alice = create_entry("Alice", "genome", mg_root)
    guard = PathGuard([mg_root])
    stamp = file_stamp(alice.config_path.lstat())

    entry_a = load_entry(alice.folder, alice.id)
    entry_b = load_entry(alice.folder, alice.id)
    entry_a.note = "alpha"
    entry_b.note = "beta"
    prep_a = prepare_catalog_save(
        entry_a, guard, allow_missing=False, expected_stamp=stamp, check_stamp=True
    )
    prep_b = prepare_catalog_save(
        entry_b, guard, allow_missing=False, expected_stamp=stamp, check_stamp=True
    )

    barrier = threading.Barrier(2, timeout=5)
    real_lock_at = genome_library.shared_file_lock_at

    def sync_lock_entry(*args: Any, **kwargs: Any) -> Any:
        barrier.wait()
        return real_lock_at(*args, **kwargs)

    monkeypatch.setattr(genome_library, "shared_file_lock_at", sync_lock_entry)

    def attempt(prep: Any) -> BaseException | None:
        try:
            save_catalog(prep)
        except BaseException as error:  # noqa: BLE001 - inspected below
            return error
        return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_a = pool.submit(attempt, prep_a)
        fut_b = pool.submit(attempt, prep_b)
        outcomes = {"alpha": fut_a.result(timeout=10), "beta": fut_b.result(timeout=10)}

    winners = [name for name, err in outcomes.items() if err is None]
    losers = [err for err in outcomes.values() if err is not None]
    assert len(winners) == 1
    assert len(losers) == 1
    assert isinstance(losers[0], RequestError)
    assert (losers[0].status, losers[0].code) == (409, "library_changed")
    assert load_entry(alice.folder, alice.id).note == winners[0]
    assert [p.name for p in alice.folder.iterdir()] == [GENOME_CONFIG_NAME]

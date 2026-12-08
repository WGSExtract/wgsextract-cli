"""Deletion-safety edge cases from #2275: concurrent catalog saves, folder-scan
origin marks, deep legacy subtrees, an inaccessible My Genomes root, an
unlist whose registry write fails after a conflicting catalog's save, and a
multi-catalog origin change whose second save fails. Each fails closed."""

from __future__ import annotations

import errno
import os
import sys
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from tests.server_helpers import Client, _serve
from tests.test_server_library import _choice, _inventory
from wgsextract_cli.core import genome_library
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.genome_library import GENOME_CONFIG_NAME
from wgsextract_cli.core.mygenomes.catalog import Entry, create_entry, load_entry
from wgsextract_cli.core.mygenomes.plan import add_files, catalog_file
from wgsextract_cli.server import library_registry as server_registry
from wgsextract_cli.server.library_catalog_io import save_catalog
from wgsextract_cli.server.library_catalog_sync import prepare_mygenomes_origins
from wgsextract_cli.server.operations import PathGuard, RequestError


def _make_file(path: Path, data: bytes = b"synthetic") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _vcf(path: Path, sample: str = "SAMPLE1") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=248956422>\n"
        f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{sample}\n",
        encoding="utf-8",
    )
    return path


def _lab_entry(name: str, filename: str, mg_root: Path) -> tuple[Entry, Path]:
    entry = create_entry(name, "genome", mg_root)
    lab_file = _make_file(entry.folder / filename, f"{name}-lab".encode())
    add_files(entry, [catalog_file(lab_file, mg_root, origin="lab")])
    entry.save()
    return entry, lab_file


def _by_name(person: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["name"]: item for item in person["files"]}


def _people_by_name(inv: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {person["name"]: person for person in inv["people"]}


def _refused_deletion(client: Client, person: Mapping[str, Any], file_id: str) -> str:
    """Ask to delete ``file_id`` as ``person``'s output; return the refusal code."""
    status, preview = client.request(
        "GET", f"/library/people/{person['id']}/removable-outputs"
    )
    assert status == 200
    assert file_id not in {item["id"] for item in preview["files"]}
    status, refused = client.request(
        "POST",
        f"/library/people/{person['id']}/remove",
        {
            "version": preview["version"],
            "confirmed": True,
            "delete_outputs": True,
            "delete_file_ids": [file_id],
        },
    )
    assert status in (403, 404, 409), refused
    return str(refused["error"]["code"])


def _hold_first_catalog_rename(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[threading.Event, threading.Event]:
    """Stop the first ``genome-config.toml`` rename, past its save's stamp
    check, until the returned ``release`` is set; ``renaming`` is set once it
    is held. Later renames go ahead."""
    renaming = threading.Event()
    release = threading.Event()
    real_replace = os.replace

    def first_held_replace(source: Any, target: Any, **kwargs: Any) -> None:
        if Path(target).name == GENOME_CONFIG_NAME and not renaming.is_set():
            renaming.set()
            assert release.wait(30)
        real_replace(source, target, **kwargs)

    monkeypatch.setattr(os, "replace", first_held_replace)
    return renaming, release


def test_2275_a_cli_save_waits_for_a_server_save_and_never_overwrites_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))
    alice, alice_bam = _lab_entry("Alice", "alice.bam", mg_root)
    server_save = prepare_mygenomes_origins(
        alice.folder, PathGuard([mg_root]), [(alice_bam, "generated")]
    )
    assert server_save is not None
    cli_entry = load_entry(alice.folder, alice.id)
    cli_entry.note = "set from the CLI"

    renaming, release = _hold_first_catalog_rename(monkeypatch)
    errors: dict[str, BaseException] = {}

    def run(name: str, save: Any) -> None:
        try:
            save()
        except BaseException as error:  # noqa: BLE001 - reported below
            errors[name] = error

    server = threading.Thread(
        target=run, args=("server", lambda: save_catalog(server_save))
    )
    server.start()
    assert renaming.wait(30)
    # The server has passed its stamp check and is about to rename.
    cli = threading.Thread(target=run, args=("cli", cli_entry.save))
    cli.start()
    cli.join(0.5)
    still_waiting = cli.is_alive()
    release.set()
    server.join(30)
    cli.join(30)

    assert still_waiting
    assert "server" not in errors
    assert isinstance(errors.get("cli"), genome_library.GenomeConfigChanged)
    saved = load_entry(alice.folder, alice.id)
    record = saved.find(alice_bam)
    assert record is not None and record.origin == "generated"
    assert saved.note == ""
    assert sorted(p.name for p in alice.folder.iterdir()) == [
        "alice.bam",
        GENOME_CONFIG_NAME,
    ]


def test_2275_two_simultaneous_server_saves_keep_the_first_and_refuse_the_second(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))
    alice, alice_bam = _lab_entry("Alice", "alice.bam", mg_root)
    other = _make_file(alice.folder / "other.bam", b"other")
    guard = PathGuard([mg_root])
    first = prepare_mygenomes_origins(alice.folder, guard, [(alice_bam, "generated")])
    second = prepare_mygenomes_origins(alice.folder, guard, [(other, "lab")])
    assert first is not None and second is not None

    renaming, release = _hold_first_catalog_rename(monkeypatch)
    errors: dict[str, BaseException] = {}

    def run(name: str, prepared: Any) -> None:
        try:
            save_catalog(prepared)
        except BaseException as error:  # noqa: BLE001 - reported below
            errors[name] = error

    one = threading.Thread(target=run, args=("first", first))
    one.start()
    assert renaming.wait(30)
    two = threading.Thread(target=run, args=("second", second))
    two.start()
    two.join(0.5)
    release.set()
    one.join(30)
    two.join(30)

    assert "first" not in errors
    refused = errors.get("second")
    assert isinstance(refused, RequestError)
    assert (refused.status, refused.code) == (409, "library_changed")
    saved = load_entry(alice.folder, alice.id)
    record = saved.find(alice_bam)
    assert record is not None and record.origin == "generated"
    assert saved.find(other) is None


def test_2275_folder_scan_keeps_a_registry_only_lab_mark(
    tmp_path: Path,
) -> None:
    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    intake = tmp_path / "intake"
    varqc = _vcf(intake / "Jane" / "sample_VarQC.vcf", "JANE1")

    with _serve(
        tmp_path / "state",
        [intake],
        browse_roots=[intake],
        mygenomes_root=mg_root,
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        [listed] = _by_name(_people_by_name(inv)["Jane"]).values()
        assert listed["origin"] == "generated"
        # No catalog records the file: library.json alone holds this mark.
        status, marked = client.request(
            "POST",
            "/library/files/origin",
            {"version": inv["version"], "file_ids": [listed["id"]], "origin": "lab"},
        )
        assert status == 200, marked
        [relisted] = _by_name(_people_by_name(_inventory(client))["Jane"]).values()
        assert relisted["origin"] == "lab"

        status, scanned = client.request(
            "POST", "/library/scan", {"path": str(intake / "Jane")}
        )
        assert status == 200, scanned
        proposed = [f for item in scanned["entries"] for f in item["files"]]
        assert [(Path(f["path"]).name, f["origin"]) for f in proposed] == [
            ("sample_VarQC.vcf", "lab")
        ]

        status, imported = client.request(
            "POST",
            "/library/import",
            {"version": _inventory(client)["version"], "plan": scanned},
        )
        assert status == 200, imported

    [entry_id] = [item["id"] for item in imported["imported"]]
    record = load_entry(mg_root / entry_id, entry_id).find(varqc)
    assert record is not None and record.origin == "lab"


def test_2275_a_lab_catalog_deep_under_a_legacy_folder_protects_an_external_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared_catalog: bool
) -> None:
    mg_root = tmp_path / "mygenomes"
    shared_root = tmp_path / "shared"
    ext_vcf = _make_file(shared_root / "Shared" / "sample_VarQC.vcf.gz", b"lab-vcf")
    _make_file(mg_root / "Legacy" / "legacy.bam", b"legacy-lab-bam")
    deep_parent = mg_root / "Legacy" / "L2" / "L3"
    deep_parent.mkdir(parents=True)
    deep = create_entry("L4", "genome", deep_parent)
    add_files(deep, [catalog_file(ext_vcf, deep_parent, origin="lab")])
    deep.save()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))

    with _serve(
        tmp_path / "state",
        [shared_root, mg_root],
        browse_roots=[shared_root, mg_root],
        allow_destructive=True,
        mygenomes_root=mg_root if shared_catalog else None,
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        [(person, vcf)] = [
            (person, item)
            for person in inv["people"]
            for item in person["files"]
            if item["name"] == "sample_VarQC.vcf.gz"
        ]
        assert vcf["origin"] == "lab"
        assert _refused_deletion(client, person, vcf["id"]) == "lab_file_protected"
    assert ext_vcf.exists()


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="needs POSIX directory permissions that bind the current user",
)
def test_2275_an_unreadable_mygenomes_root_blocks_output_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library_root = tmp_path / "library"
    mg_root = library_root / "mygenomes"
    ext_vcf = _make_file(
        library_root / "Shared" / "sample_VarQC.vcf.gz", b"maybe-lab-vcf"
    )
    hidden = create_entry("Hidden", "genome", mg_root)
    add_files(hidden, [catalog_file(ext_vcf, mg_root, origin="lab")])
    hidden.save()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))

    mg_root.chmod(0o000)
    try:
        with _serve(
            tmp_path / "state",
            [library_root],
            browse_roots=[library_root],
            allow_destructive=True,
        ) as client:
            inv = _inventory(client, including_unlisted=True)
            shared = _people_by_name(inv)["Shared"]
            vcf = _by_name(shared)["sample_VarQC.vcf.gz"]
            status, preview = client.request(
                "GET", f"/library/people/{shared['id']}/removable-outputs"
            )
            assert status == 200
            assert preview["destructive_allowed"] is False
            status, denied = client.request(
                "POST",
                f"/library/people/{shared['id']}/remove",
                {
                    "version": preview["version"],
                    "confirmed": True,
                    "delete_outputs": True,
                    "delete_file_ids": [vcf["id"]],
                },
            )
            assert (status, denied["error"]["code"]) == (409, "provenance_incomplete")
    finally:
        mg_root.chmod(0o755)
    assert ext_vcf.exists()


def test_2275_unlist_with_a_conflicting_catalog_survives_a_failed_registry_write(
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

    real_write = server_registry.atomic_write

    def fail_once_alice_dropped_it(path: Path, data: bytes) -> None:
        if load_entry(alice.folder, alice.id).find(varqc) is None:
            raise OSError(errno.ENOSPC, "No space left on device")
        real_write(path, data)

    with _serve(
        tmp_path / "state", [mg_root], browse_roots=[mg_root], allow_destructive=True
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        people = _people_by_name(inv)
        file_id = _by_name(people["Alice"])["sample_VarQC.vcf.gz"]["id"]
        assert _by_name(people["Alice"])["sample_VarQC.vcf.gz"]["origin"] == "lab"

        with monkeypatch.context() as mp:
            mp.setattr(server_registry, "atomic_write", fail_once_alice_dropped_it)
            status, failed = client.request(
                "POST",
                "/library/files/visibility",
                {
                    "version": inv["version"],
                    "confirmed": True,
                    "listed": False,
                    "file_ids": [file_id],
                },
            )
        assert (status, failed["error"]["code"]) == (500, "registry_save_failed")
        assert load_entry(alice.folder, alice.id).is_excluded(varqc)

        # Unlisted before Alice's record went, so Bob's "generated" can't make
        # it deletable, and the restore still has Alice's lab record.
        after = _inventory(client, including_unlisted=True)
        assert [item["id"] for item in after["unlisted"]] == [file_id]
        for person in after["people"]:
            assert _refused_deletion(client, person, file_id) == "not_found"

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
        final = _inventory(client, including_unlisted=True)
        assert final["unlisted"] == []
        listed = _by_name(_people_by_name(final)["Alice"])["sample_VarQC.vcf.gz"]
        assert listed["origin"] == "lab"
    record = load_entry(alice.folder, alice.id).find(varqc)
    assert record is not None and record.origin == "lab"
    assert varqc.exists()


def test_2275_unlist_whose_catalog_save_fails_leaves_the_registry_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))
    alice, varqc = _lab_entry("Alice", "sample_VarQC.vcf.gz", mg_root)
    reg_path = tmp_path / "state" / "state" / "library.json"
    real_replace = os.replace

    def failing_catalog_replace(src: Any, dst: Any, **kwargs: Any) -> None:
        if Path(dst).name == GENOME_CONFIG_NAME:
            raise OSError(errno.ENOSPC, "No space left on device")
        real_replace(src, dst, **kwargs)

    with _serve(
        tmp_path / "state", [mg_root], browse_roots=[mg_root], allow_destructive=True
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        file_id = _by_name(_people_by_name(inv)["Alice"])["sample_VarQC.vcf.gz"]["id"]
        before = reg_path.read_bytes() if reg_path.exists() else None
        with monkeypatch.context() as mp:
            mp.setattr(os, "replace", failing_catalog_replace)
            status, failed = client.request(
                "POST",
                "/library/files/visibility",
                {
                    "version": inv["version"],
                    "confirmed": True,
                    "listed": False,
                    "file_ids": [file_id],
                },
            )
        assert (status, failed["error"]["code"]) == (500, "catalog_save_failed")
        assert (reg_path.read_bytes() if reg_path.exists() else None) == before
        assert _inventory(client, including_unlisted=True)["unlisted"] == []
    record = load_entry(alice.folder, alice.id).find(varqc)
    assert record is not None and record.origin == "lab"


def test_2275_origin_change_reports_which_files_of_one_person_were_applied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))
    alice, alice_bam = _lab_entry("Alice", "alice.bam", mg_root)
    carol, carol_bam = _lab_entry("Carol", "carol.bam", mg_root)
    _lab_entry("Bob", "bob.bam", mg_root)
    carol_before = carol.config_path.read_bytes()
    real_replace = os.replace
    catalog_saves = 0

    def second_catalog_fails(src: Any, dst: Any, **kwargs: Any) -> None:
        nonlocal catalog_saves
        if Path(dst).name == GENOME_CONFIG_NAME:
            catalog_saves += 1
            if catalog_saves == 2:
                raise OSError(errno.ENOSPC, "No space left on device")
        real_replace(src, dst, **kwargs)

    with _serve(
        tmp_path / "state", [mg_root], browse_roots=[mg_root], allow_destructive=True
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        bob_id = _people_by_name(inv)["Bob"]["id"]
        _, listing = client.request("GET", "/browse")
        root_id = listing["entries"][0]["root"]
        for relative in ("Alice/alice.bam", "Carol/carol.bam"):
            status, moved = client.request(
                "POST",
                "/library/register",
                {
                    **_choice(client, root_id, relative),
                    "person_id": bob_id,
                    "version": inv["version"],
                },
            )
            assert status == 200, moved
            inv = _inventory(client, including_unlisted=True)
        bob_files = _by_name(_people_by_name(inv)["Bob"])
        file_ids = [bob_files["alice.bam"]["id"], bob_files["carol.bam"]["id"]]

        with monkeypatch.context() as mp:
            mp.setattr(os, "replace", second_catalog_fails)
            status, failed = client.request(
                "POST",
                "/library/files/origin",
                {
                    "version": inv["version"],
                    "file_ids": file_ids,
                    "origin": "generated",
                },
            )
        assert (status, failed["error"]["code"]) == (500, "catalog_save_failed")
        message = failed["error"]["message"]
        assert "Applied: Bob (alice.bam)." in message
        assert "Not applied: Bob (carol.bam)." in message

        after = _by_name(_people_by_name(_inventory(client))["Bob"])
        assert after["alice.bam"]["origin"] == "generated"
        assert after["carol.bam"]["origin"] == "lab"
    assert carol.config_path.read_bytes() == carol_before
    record = load_entry(alice.folder, alice.id).find(alice_bam)
    assert record is not None and record.origin == "generated"
    assert carol_bam.exists()

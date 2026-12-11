"""Catalog-interaction deletion-safety regression tests for #2255."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.server_helpers import _serve
from tests.test_server_library import _choice, _inventory
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.genome_library import GENOME_CONFIG_NAME
from wgsextract_cli.core.mygenomes.catalog import Entry, create_entry, load_entry
from wgsextract_cli.core.mygenomes.plan import add_files, catalog_file
from wgsextract_cli.server import library_browse, library_catalog_io
from wgsextract_cli.server import library_metadata as server_metadata
from wgsextract_cli.server.library_catalog_io import (
    PreparedCatalogSave,
    save_catalog,
)
from wgsextract_cli.server.library_catalog_sync import prepare_mygenomes_origins
from wgsextract_cli.server.operations import PathGuard

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib


def _make_file(path: Path, data: bytes = b"synthetic") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _by_name(person: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["name"]: item for item in person["files"]}


def _people_by_name(inv: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {person["name"]: person for person in inv["people"]}


def test_2255_mark_lab_then_set_default_preserves_lab_origin_and_blocks_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared_catalog: bool
) -> None:
    mg_root = tmp_path / "mygenomes"
    shared_root = tmp_path / "shared"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))

    alice = create_entry("Alice", "genome", mg_root)
    alice_bam = _make_file(alice.folder / "alice.bam", b"alice-own-bam")
    add_files(alice, [catalog_file(alice_bam, mg_root)])
    alice_rec = alice.find(alice_bam)
    assert alice_rec is not None
    alice_rec.origin = "lab"
    alice.save()

    # External file whose path triggers generated_origin() heuristic (under wgse/).
    ext_bam = _make_file(shared_root / "wgse" / "sample.bam", b"external-lab-bam")

    with _serve(
        tmp_path / "state",
        [mg_root, shared_root],
        browse_roots=[mg_root, shared_root],
        allow_destructive=True,
        mygenomes_root=mg_root if shared_catalog else None,
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        alice_id = _people_by_name(inv)["Alice"]["id"]

        _, listing = client.request("GET", "/browse")
        shared_entry = next(
            item for item in listing["entries"] if item["name"] == "shared"
        )
        choice = _choice(client, shared_entry["root"], "wgse/sample.bam")
        status, reg = client.request(
            "POST",
            "/library/register",
            {**choice, "person_id": alice_id, "version": inv["version"]},
        )
        assert status == 200

        inv2 = _inventory(client, including_unlisted=True)
        assert inv2["version"] == reg["version"]
        sample_file = _by_name(_people_by_name(inv2)["Alice"])["sample.bam"]
        assert sample_file["origin"] == "generated"

        # 1. Mark Lab — stored only in registry.origins since no catalog lists it
        #    yet; a shared catalog registration already recorded it for Alice.
        status, marked = client.request(
            "POST",
            "/library/files/origin",
            {
                "version": inv2["version"],
                "file_ids": [sample_file["id"]],
                "origin": "lab",
            },
        )
        assert status == 200
        marked_rec = load_entry(alice.folder, alice.id).find(ext_bam)
        if shared_catalog:
            assert marked_rec is not None and marked_rec.origin == "lab"
        else:
            assert marked_rec is None

        inv3 = _inventory(client, including_unlisted=True)
        assert inv3["version"] == marked["version"]
        assert _by_name(_people_by_name(inv3)["Alice"])["sample.bam"]["origin"] == "lab"

        # 2. Set as Alice's default alignment — must record origin = "lab" in catalog.
        status, defaulted = client.request(
            "POST",
            f"/library/people/{alice_id}/primary",
            {"version": inv3["version"], "file_id": sample_file["id"]},
        )
        assert status == 200

        reloaded = load_entry(alice.folder, alice.id)
        reloaded_rec = reloaded.find(ext_bam)
        assert reloaded_rec is not None and reloaded_rec.origin == "lab"

        inv4 = _inventory(client, including_unlisted=True)
        assert inv4["version"] == defaulted["version"]
        updated = _by_name(_people_by_name(inv4)["Alice"])["sample.bam"]
        assert updated["origin"] == "lab"
        assert updated.get("primary") is True

        # 3. Removable outputs must be empty and deletion must return 403.
        status, preview = client.request(
            "GET", f"/library/people/{alice_id}/removable-outputs"
        )
        assert status == 200
        assert preview["files"] == []

        status, refused = client.request(
            "POST",
            f"/library/people/{alice_id}/remove",
            {
                "version": preview["version"],
                "confirmed": True,
                "delete_outputs": True,
                "delete_file_ids": [sample_file["id"]],
            },
        )
        assert (status, refused["error"]["code"]) == (403, "lab_file_protected")
        assert ext_bam.exists()


def test_2255_restore_while_catalog_unreadable_raises_409_and_keeps_visibility_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared_catalog: bool
) -> None:
    mg_root = tmp_path / "mygenomes"
    shared_root = tmp_path / "shared"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))

    alice = create_entry("Alice", "genome", mg_root)
    alice_bam = _make_file(alice.folder / "alice.bam", b"alice-bam")
    ext_vcf = _make_file(
        shared_root / "wgse" / "sample_VarQC.vcf.gz", b"external-lab-vcf"
    )
    add_files(
        alice,
        [catalog_file(alice_bam, mg_root), catalog_file(ext_vcf, mg_root)],
    )
    for target in (alice_bam, ext_vcf):
        rec = alice.find(target)
        assert rec is not None
        rec.origin = "lab"
    alice.save()

    with _serve(
        tmp_path,
        [mg_root, shared_root],
        browse_roots=[mg_root, shared_root],
        allow_destructive=True,
        mygenomes_root=mg_root if shared_catalog else None,
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        alice_id = _people_by_name(inv)["Alice"]["id"]

        # Assign ext_vcf to Alice so it is owned by Alice and tracked by her catalog.
        _, listing = client.request("GET", "/browse")
        shared_entry = next(
            item for item in listing["entries"] if item["name"] == "shared"
        )
        choice = _choice(client, shared_entry["root"], "wgse/sample_VarQC.vcf.gz")
        status, reg = client.request(
            "POST",
            "/library/register",
            {**choice, "person_id": alice_id, "version": inv["version"]},
        )
        assert status == 200

        inv2 = _inventory(client, including_unlisted=True)
        assert inv2["version"] == reg["version"]
        vcf_file = _by_name(_people_by_name(inv2)["Alice"])["sample_VarQC.vcf.gz"]
        assert vcf_file["origin"] == "lab"

        # Unlist ext_vcf: catalog record moves into registry.visibility[fid]["mygenomes"],
        # or stays in the shared catalog marked hidden.
        status, _ = client.request(
            "POST",
            "/library/files/visibility",
            {
                "version": inv2["version"],
                "confirmed": True,
                "file_ids": [vcf_file["id"]],
                "listed": False,
            },
        )
        assert status == 200
        unlisted_rec = load_entry(alice.folder, alice.id).find(ext_vcf)
        if shared_catalog:
            assert unlisted_rec is not None and unlisted_rec.hidden
            assert unlisted_rec.origin == "lab"
        else:
            assert unlisted_rec is None

        # Corrupt Alice's genome-config.toml so it is unreadable during restore.
        good_toml = alice.config_path.read_text(encoding="utf-8")
        alice.config_path.write_text("[entry\nbroken = true\n", encoding="utf-8")

        inv3 = _inventory(client, including_unlisted=True)
        if shared_catalog:
            # Which files the unreadable catalog hides is unknown, so they are
            # listed from their folders with destructive removal blocked.
            [holder] = [
                person
                for person in inv3["people"]
                if any(item["id"] == vcf_file["id"] for item in person["files"])
            ]
            status, blocked = client.request(
                "GET", f"/library/people/{holder['id']}/removable-outputs"
            )
            assert (status, blocked["destructive_allowed"]) == (200, False)
        else:
            assert any(item["id"] == vcf_file["id"] for item in inv3["unlisted"])

        status, conflict = client.request(
            "POST",
            "/library/files/visibility",
            {
                "version": inv3["version"],
                "confirmed": True,
                "file_ids": [vcf_file["id"]],
                "listed": True,
            },
        )
        # Shared: the file is listed again, so there is nothing to restore.
        assert (status, conflict["error"]["code"]) == (
            (404, "not_found") if shared_catalog else (409, "conflict")
        )
        assert (
            alice.config_path.read_text(encoding="utf-8") == "[entry\nbroken = true\n"
        )

        # Saved visibility record with its lab catalog snapshot must still exist,
        # and no registry origin fallback should be masking a lost catalog record.
        reg_json = json.loads(
            (tmp_path / "state" / "library.json").read_text(encoding="utf-8")
        )
        assert vcf_file["id"] not in reg_json.get("origins", {})
        if not shared_catalog:
            saved_vis = reg_json["visibility"][vcf_file["id"]]
            assert saved_vis["hidden"] is True
            assert saved_vis["mygenomes"]["catalog"]["origin"] == "lab"

        # Repair catalog and retry restore: lab mark returns to catalog and blocks deletion.
        alice.config_path.write_text(good_toml, encoding="utf-8")
        inv4 = _inventory(client, including_unlisted=True)
        status, _ = client.request(
            "POST",
            "/library/files/visibility",
            {
                "version": inv4["version"],
                "confirmed": True,
                "file_ids": [vcf_file["id"]],
                "listed": True,
            },
        )
        assert status == 200

        reloaded_rec = load_entry(alice.folder, alice.id).find(ext_vcf)
        assert reloaded_rec is not None and reloaded_rec.origin == "lab"

        status, preview = client.request(
            "GET", f"/library/people/{alice_id}/removable-outputs"
        )
        assert status == 200
        assert preview["files"] == []

        status, refused = client.request(
            "POST",
            f"/library/people/{alice_id}/remove",
            {
                "version": preview["version"],
                "confirmed": True,
                "delete_outputs": True,
                "delete_file_ids": [vcf_file["id"]],
            },
        )
        assert (status, refused["error"]["code"]) == (403, "lab_file_protected")
        assert ext_vcf.exists()


def test_2255_unlist_reads_catalog_once_and_rejects_mid_unlist_cli_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared_catalog: bool
) -> None:
    mg_root = tmp_path / "mygenomes"
    shared_root = tmp_path / "shared"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))

    alice = create_entry("Alice", "genome", mg_root)
    alice_bam = _make_file(alice.folder / "alice.bam", b"alice-bam")
    ext_vcf = _make_file(
        shared_root / "wgse" / "sample_VarQC.vcf.gz", b"external-lab-vcf"
    )
    add_files(
        alice,
        [catalog_file(alice_bam, mg_root), catalog_file(ext_vcf, mg_root)],
    )
    for target in (alice_bam, ext_vcf):
        rec = alice.find(target)
        assert rec is not None
        rec.origin = "lab"
    alice.save()

    with _serve(
        tmp_path / "state",
        [mg_root, shared_root],
        browse_roots=[mg_root, shared_root],
        allow_destructive=True,
        mygenomes_root=mg_root if shared_catalog else None,
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        alice_id = _people_by_name(inv)["Alice"]["id"]

        _, listing = client.request("GET", "/browse")
        shared_entry = next(
            item for item in listing["entries"] if item["name"] == "shared"
        )
        choice = _choice(client, shared_entry["root"], "wgse/sample_VarQC.vcf.gz")
        status, reg = client.request(
            "POST",
            "/library/register",
            {**choice, "person_id": alice_id, "version": inv["version"]},
        )
        assert status == 200

        inv2 = _inventory(client, including_unlisted=True)
        assert inv2["version"] == reg["version"]
        vcf_file = _by_name(_people_by_name(inv2)["Alice"])["sample_VarQC.vcf.gz"]

        # Part A: concurrent CLI edit between the single load and save_catalog returns 409.
        orig_loads = tomllib.loads
        orig_prepare = server_metadata.prepare_mygenomes_unlist
        orig_save = save_catalog
        unlist_toml_reads = 0
        in_prepare = False
        inject_cli_edit = True

        def counting_loads(text: str, /, *args: Any, **kwargs: Any) -> dict[str, Any]:
            nonlocal unlist_toml_reads
            if in_prepare:
                unlist_toml_reads += 1
            return orig_loads(text, *args, **kwargs)

        def wrapped_prepare(*args: Any, **kwargs: Any) -> Any:
            nonlocal in_prepare
            in_prepare = True
            try:
                return orig_prepare(*args, **kwargs)
            finally:
                in_prepare = False

        def cli_edit() -> None:
            nonlocal inject_cli_edit
            inject_cli_edit = False
            cli_entry = load_entry(alice.folder, alice.id)
            cli_entry.first_tested = "2024-cli-concurrent-edit"
            orig_entry_save(cli_entry)

        def racing_save(prepared: PreparedCatalogSave) -> None:
            if inject_cli_edit:
                cli_edit()
            orig_save(prepared)

        # The shared catalog path saves through Entry.save instead.
        orig_entry_save = Entry.save

        def racing_entry_save(entry: Entry) -> None:
            if inject_cli_edit:
                cli_edit()
            orig_entry_save(entry)

        monkeypatch.setattr(tomllib, "loads", counting_loads)
        monkeypatch.setattr(
            server_metadata, "prepare_mygenomes_unlist", wrapped_prepare
        )
        monkeypatch.setattr(server_metadata, "save_catalog", racing_save)
        monkeypatch.setattr(Entry, "save", racing_entry_save)

        status, conflict = client.request(
            "POST",
            "/library/files/visibility",
            {
                "version": inv2["version"],
                "confirmed": True,
                "file_ids": [vcf_file["id"]],
                "listed": False,
            },
        )
        assert (status, conflict["error"]["code"]) == (409, "library_changed")
        # The read count covers the library.json path's single catalog load.
        assert unlist_toml_reads == (0 if shared_catalog else 1)
        assert load_entry(alice.folder, alice.id).first_tested == (
            "2024-cli-concurrent-edit"
        )
        kept = load_entry(alice.folder, alice.id).find(ext_vcf)
        assert kept is not None and not kept.hidden and kept.origin == "lab"

        # Part B: normal unlist reads the catalog once (capture + prepare share one load).
        inv3 = _inventory(client, including_unlisted=True)
        unlist_toml_reads = 0
        status, _ = client.request(
            "POST",
            "/library/files/visibility",
            {
                "version": inv3["version"],
                "confirmed": True,
                "file_ids": [vcf_file["id"]],
                "listed": False,
            },
        )
        assert status == 200
        assert unlist_toml_reads == (0 if shared_catalog else 1)


def test_2255_catalog_under_legacy_folder_is_discovered_and_protects_external_lab_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared_catalog: bool
) -> None:
    mg_root = tmp_path / "mygenomes"
    shared_root = tmp_path / "shared"
    legacy_dir = mg_root / "Legacy"
    _make_file(legacy_dir / "legacy.bam", b"legacy-lab-bam")

    ext_vcf = _make_file(
        shared_root / "Shared" / "sample_VarQC.vcf.gz", b"external-lab-varqc"
    )

    # Nested catalog under a legacy data folder, with no genome files of its own
    # (so sub/ is not a scanned person folder and must be found by overlay discovery).
    sub_entry = create_entry("sub", "genome", legacy_dir)
    add_files(sub_entry, [catalog_file(ext_vcf, legacy_dir)])
    sub_rec = sub_entry.find(ext_vcf)
    assert sub_rec is not None
    sub_rec.origin = "lab"
    sub_entry.save()
    assert (legacy_dir / "sub" / GENOME_CONFIG_NAME).is_file()

    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))
    with _serve(
        tmp_path / "state",
        [shared_root, mg_root],
        browse_roots=[shared_root, mg_root],
        allow_destructive=True,
        mygenomes_root=mg_root if shared_catalog else None,
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        shared_person = _people_by_name(inv)["Shared"]
        vcf = _by_name(shared_person)["sample_VarQC.vcf.gz"]
        assert vcf["origin"] == "lab"

        status, preview = client.request(
            "GET", f"/library/people/{shared_person['id']}/removable-outputs"
        )
        assert status == 200
        assert preview["destructive_allowed"] is True
        assert preview["files"] == []

        status, refused = client.request(
            "POST",
            f"/library/people/{shared_person['id']}/remove",
            {
                "version": preview["version"],
                "confirmed": True,
                "delete_outputs": True,
                "delete_file_ids": [vcf["id"]],
            },
        )
        assert (status, refused["error"]["code"]) == (403, "lab_file_protected")
        assert ext_vcf.exists()


def test_2269_online_only_catalog_blocks_deletion_without_opening_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared_catalog: bool
) -> None:
    """An online-only genome-config.toml must never be opened during snapshot or
    discovery, and must fail closed so destructive_allowed is false."""
    import builtins
    import os

    from tests.test_online_only_files import (
        _CLOUD_REPARSE_TAG,
        _cloud_stat_key,
        _patch_cloud_stats,
    )
    from wgsextract_cli.core.paths import FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS

    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))

    alice = create_entry("Alice", "genome", mg_root)
    alice_lab_vcf = _make_file(alice.folder / "sample_VarQC.vcf.gz", b"alice-lab-varqc")
    add_files(alice, [catalog_file(alice_lab_vcf, mg_root)])
    alice_rec = alice.find(alice_lab_vcf)
    assert alice_rec is not None
    alice_rec.origin = "lab"
    alice.save()

    bob = create_entry("Bob", "genome", mg_root)
    bob_gen_vcf = _make_file(bob.folder / "wgse" / "bob_out.vcf.gz", b"bob-gen-vcf")
    add_files(bob, [catalog_file(bob_gen_vcf, mg_root)])
    bob.save()

    alice_cfg_stat = alice.config_path.stat()
    alice_cfg_id = (alice_cfg_stat.st_dev, alice_cfg_stat.st_ino)
    real_os_stat = os.stat
    real_open = builtins.open
    real_os_open = os.open
    real_read_bytes = Path.read_bytes
    attempts: list[str] = []

    def _matches_alice_cfg(target: Any, *, dir_fd: int | None = None) -> bool:
        if not isinstance(target, (str, os.PathLike)):
            return False
        try:
            info = (
                real_os_stat(target, dir_fd=dir_fd, follow_symlinks=False)
                if dir_fd is not None
                else real_os_stat(target, follow_symlinks=False)
            )
        except OSError:
            return False
        return (info.st_dev, info.st_ino) == alice_cfg_id

    def guarded_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        if _matches_alice_cfg(file):
            attempts.append(f"open:{file}")
            raise AssertionError(f"Unexpected open() on online-only config: {file}")
        return real_open(file, *args, **kwargs)

    def guarded_os_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if _matches_alice_cfg(path, dir_fd=kwargs.get("dir_fd")):
            attempts.append(f"os.open:{path}")
            raise AssertionError(f"Unexpected os.open() on online-only config: {path}")
        return real_os_open(path, flags, *args, **kwargs)

    def guarded_read_bytes(self: Path) -> bytes:
        if _matches_alice_cfg(self):
            attempts.append(f"read_bytes:{self}")
            raise AssertionError(
                f"Unexpected read_bytes() on online-only config: {self}"
            )
        return real_read_bytes(self)

    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(alice_cfg_stat): (
                FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
                _CLOUD_REPARSE_TAG,
            )
        },
    )
    monkeypatch.setattr(builtins, "open", guarded_open)
    monkeypatch.setattr(os, "open", guarded_os_open)
    monkeypatch.setattr(os, "supports_dir_fd", os.supports_dir_fd | {guarded_os_open})
    monkeypatch.setattr(Path, "read_bytes", guarded_read_bytes)

    with _serve(
        tmp_path / "state",
        [mg_root],
        browse_roots=[mg_root],
        allow_destructive=True,
        mygenomes_root=mg_root if shared_catalog else None,
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        people = _people_by_name(inv)
        alice_person = people["Alice"]
        bob_person = people["Bob"]
        alice_vcf = _by_name(alice_person)["sample_VarQC.vcf.gz"]
        bob_vcf = _by_name(bob_person)["bob_out.vcf.gz"]

        # Alice's own online-only catalog blocks deletion without reading it.
        status, alice_preview = client.request(
            "GET", f"/library/people/{alice_person['id']}/removable-outputs"
        )
        assert status == 200
        assert alice_preview["destructive_allowed"] is False

        status, alice_denied = client.request(
            "POST",
            f"/library/people/{alice_person['id']}/remove",
            {
                "version": alice_preview["version"],
                "confirmed": True,
                "delete_outputs": True,
                "delete_file_ids": [alice_vcf["id"]],
            },
        )
        assert (status, alice_denied["error"]["code"]) == (
            409,
            "provenance_incomplete",
        )
        assert "online-only" in alice_denied["error"]["message"]
        assert alice_lab_vcf.exists()

        # Bob's deletion is also blocked because MyGenomes catalog discovery
        # encountered Alice's online-only genome-config.toml.
        status, bob_preview = client.request(
            "GET", f"/library/people/{bob_person['id']}/removable-outputs"
        )
        assert status == 200
        assert bob_preview["destructive_allowed"] is False

        status, bob_denied = client.request(
            "POST",
            f"/library/people/{bob_person['id']}/remove",
            {
                "version": bob_preview["version"],
                "confirmed": True,
                "delete_outputs": True,
                "delete_file_ids": [bob_vcf["id"]],
            },
        )
        assert (status, bob_denied["error"]["code"]) == (
            409,
            "provenance_incomplete",
        )
        assert "online-only" in bob_denied["error"]["message"]
        assert bob_gen_vcf.exists()

    assert attempts == []


def test_2304_malformed_files_record_blocks_destructive_removal_but_lists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared_catalog: bool
) -> None:
    mg_root = tmp_path / "mygenomes"
    dan_vcf = _make_file(mg_root / "Dan" / "wgse" / "dan_out.vcf.gz", b"dan-vcf")
    # A record without a role would be dropped silently when read.
    (mg_root / "Dan" / GENOME_CONFIG_NAME).write_text(
        '[[files]]\npath = "wgse/dan_out.vcf.gz"\norigin = "lab"\n', encoding="utf-8"
    )
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))
    with _serve(
        tmp_path,
        [mg_root],
        browse_roots=[mg_root],
        allow_destructive=True,
        mygenomes_root=mg_root if shared_catalog else None,
    ) as client:
        dan = _people_by_name(_inventory(client))["Dan"]
        vcf = _by_name(dan)["dan_out.vcf.gz"]
        status, preview = client.request(
            "GET", f"/library/people/{dan['id']}/removable-outputs"
        )
        assert status == 200
        assert preview["destructive_allowed"] is False
        status, denied = client.request(
            "POST",
            f"/library/people/{dan['id']}/remove",
            {
                "version": preview["version"],
                "confirmed": True,
                "delete_outputs": True,
                "delete_file_ids": [vcf["id"]],
            },
        )

    assert (status, denied["error"]["code"]) == (409, "provenance_incomplete")
    assert dan_vcf.exists()


class _SharingViolation(PermissionError):
    """What Windows raises when a rename meets a handle that doesn't share."""

    winerror = 32


def test_2269_windows_catalog_save_renames_without_pinning_the_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows refuses to rename into a folder that a handle opened without
    write sharing, as a pinned library folder is (WinError 32)."""
    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))
    alice = create_entry("Alice", "genome", mg_root)
    alice_bam = _make_file(alice.folder / "alice.bam", b"alice-own-bam")
    add_files(alice, [catalog_file(alice_bam, mg_root)])
    alice.save()
    prepared = prepare_mygenomes_origins(
        alice.folder, PathGuard([mg_root]), [(alice_bam, "lab")]
    )
    assert prepared is not None

    pinned: list[Path] = []

    @contextmanager
    def windows_directory(
        root: Path, parts: tuple[str, ...], *, pin: bool = False
    ) -> Iterator[int]:
        folder = root.joinpath(*parts)
        pinned.extend([folder] if pin else [])
        try:
            yield 0
        finally:
            if pin:
                pinned.remove(folder)

    real_replace = os.replace

    def windows_replace(source: Path, target: Path) -> None:
        if any(Path(target).parent in (folder, *folder.parents) for folder in pinned):
            raise _SharingViolation(13, "The file is in use by another process")
        real_replace(source, target)

    windows = SimpleNamespace(platform="win32")
    monkeypatch.setattr(library_browse, "sys", windows)
    monkeypatch.setattr(library_catalog_io, "sys", windows)
    monkeypatch.setattr(
        library_browse, "windows_directory", windows_directory, raising=False
    )
    monkeypatch.setattr(library_catalog_io.os, "replace", windows_replace)
    save_catalog(prepared)

    saved = load_entry(alice.folder, alice.id).find(alice_bam)
    assert saved is not None and saved.origin == "lab"
    assert sorted(p.name for p in alice.folder.iterdir()) == [
        "alice.bam",
        GENOME_CONFIG_NAME,
    ]

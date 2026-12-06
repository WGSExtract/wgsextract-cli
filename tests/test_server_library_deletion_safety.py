"""Regression tests for #2255: deletion safety across reassignment, truncation, and batches."""

from __future__ import annotations

import errno
import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from tests.server_helpers import _serve
from tests.test_server_library import _choice, _inventory
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.genome_library import GENOME_CONFIG_NAME
from wgsextract_cli.core.mygenomes.catalog import create_entry, load_entry
from wgsextract_cli.core.mygenomes.plan import add_files, catalog_file
from wgsextract_cli.server import library as server_library
from wgsextract_cli.server import library_registry as server_registry
from wgsextract_cli.server.library import _id, file_stamp
from wgsextract_cli.server.library_catalog_tx import recover_catalog_transaction
from wgsextract_cli.server.library_lineage import LibraryIdentity, LibraryResult
from wgsextract_cli.server.library_outputs import (
    delete_verified_outputs,
    verified_indexes,
)
from wgsextract_cli.server.library_registry import LibraryRegistry
from wgsextract_cli.server.operations import PathGuard, RequestError


def _make_file(path: Path, data: bytes = b"synthetic") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _by_name(person: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["name"]: item for item in person["files"]}


def _people_by_name(inv: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {person["name"]: person for person in inv["people"]}


def test_2255_reassigned_lab_file_preserves_catalog_provenance_and_blocks_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))

    alice = create_entry("Alice", "genome", mg_root)
    alice_lab_vcf = _make_file(alice.folder / "sample_VarQC.vcf.gz", b"lab-varqc-vcf")
    alice_gen_vcf = _make_file(alice.folder / "wgse" / "alice_out.vcf.gz", b"gen-vcf")
    add_files(
        alice,
        [catalog_file(alice_lab_vcf, mg_root), catalog_file(alice_gen_vcf, mg_root)],
    )
    alice_rec = alice.find(alice_lab_vcf)
    assert alice_rec is not None
    alice_rec.origin = "lab"
    alice.save()

    bob = create_entry("Bob", "genome", mg_root)
    bob_bam = _make_file(bob.folder / "bob.bam", b"bob-lab-bam")
    bob_gen = _make_file(bob.folder / "wgse" / "bob_out.vcf.gz", b"bob-gen-vcf")
    add_files(bob, [catalog_file(bob_bam, mg_root), catalog_file(bob_gen, mg_root)])
    bob_rec = bob.find(bob_bam)
    assert bob_rec is not None
    bob_rec.origin = "lab"
    bob.save()

    with _serve(
        tmp_path, [mg_root], browse_roots=[mg_root], allow_destructive=True
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        people = _people_by_name(inv)
        assert _by_name(people["Alice"])["sample_VarQC.vcf.gz"]["origin"] == "lab"

        _, listing = client.request("GET", "/browse")
        root_id = listing["entries"][0]["root"]
        choice = _choice(client, root_id, "Alice/sample_VarQC.vcf.gz")

        # 1. Reassign Alice's lab-marked sample_VarQC.vcf.gz to Bob (another MyGenomes person).
        status, reg = client.request(
            "POST",
            "/library/register",
            {**choice, "person_id": people["Bob"]["id"], "version": inv["version"]},
        )
        assert status == 200
        inv2 = _inventory(client, including_unlisted=True)
        assert inv2["version"] == reg["version"]
        bob_files = _by_name(_people_by_name(inv2)["Bob"])
        assert bob_files["sample_VarQC.vcf.gz"]["origin"] == "lab"

        # Preview and removal for Bob must exclude Alice's lab-marked file and refuse deleting it.
        status, preview = client.request(
            "GET", f"/library/people/{people['Bob']['id']}/removable-outputs"
        )
        assert status == 200
        assert [item["name"] for item in preview["files"]] == ["bob_out.vcf.gz"]

        status, refused = client.request(
            "POST",
            f"/library/people/{people['Bob']['id']}/remove",
            {
                "version": preview["version"],
                "confirmed": True,
                "delete_outputs": True,
                "delete_file_ids": [bob_files["sample_VarQC.vcf.gz"]["id"]],
            },
        )
        assert (status, refused["error"]["code"]) == (403, "lab_file_protected")
        assert alice_lab_vcf.exists()

        # Toggling origin while assigned to Bob (who has his own MyGenomes folder)
        # must update Alice's source catalog without crashing on Bob's catalog.
        bob_toml_before = bob.config_path.read_bytes()
        status, bob_gen = client.request(
            "POST",
            "/library/files/origin",
            {
                "version": inv2["version"],
                "file_ids": [bob_files["sample_VarQC.vcf.gz"]["id"]],
                "origin": "generated",
            },
        )
        assert status == 200
        assert bob.config_path.read_bytes() == bob_toml_before
        alice_reloaded = load_entry(alice.folder, alice.id)
        alice_reloaded_rec = alice_reloaded.find(alice_lab_vcf)
        assert (
            alice_reloaded_rec is not None and alice_reloaded_rec.origin == "generated"
        )
        status, bob_lab = client.request(
            "POST",
            "/library/files/origin",
            {
                "version": bob_gen["version"],
                "file_ids": [bob_files["sample_VarQC.vcf.gz"]["id"]],
                "origin": "lab",
            },
        )
        assert status == 200
        assert bob.config_path.read_bytes() == bob_toml_before
        inv2 = _inventory(client, including_unlisted=True)
        assert inv2["version"] == bob_lab["version"]
        assert (
            _by_name(_people_by_name(inv2)["Bob"])["sample_VarQC.vcf.gz"]["origin"]
            == "lab"
        )

        # 2. Reassign the same file to a brand-new person without a MyGenomes folder.
        status, reg_new = client.request(
            "POST",
            "/library/register",
            {**choice, "name": "Carol", "version": inv2["version"]},
        )
        assert status == 200
        inv3 = _inventory(client, including_unlisted=True)
        assert inv3["version"] == reg_new["version"]
        carol = _people_by_name(inv3)["Carol"]
        carol_vcf = _by_name(carol)["sample_VarQC.vcf.gz"]
        assert carol_vcf["origin"] == "lab"

        status, carol_preview = client.request(
            "GET", f"/library/people/{carol['id']}/removable-outputs"
        )
        assert status == 200
        assert carol_preview["files"] == []

        status, carol_refused = client.request(
            "POST",
            f"/library/people/{carol['id']}/remove",
            {
                "version": carol_preview["version"],
                "confirmed": True,
                "delete_outputs": True,
                "delete_file_ids": [carol_vcf["id"]],
            },
        )
        assert (status, carol_refused["error"]["code"]) == (403, "lab_file_protected")
        assert alice_lab_vcf.exists()

        # 3. Explicitly toggling origin on the reassigned file syncs Alice's catalog cleanly.
        status, rev_gen = client.request(
            "POST",
            "/library/files/origin",
            {
                "version": inv3["version"],
                "file_ids": [carol_vcf["id"]],
                "origin": "generated",
            },
        )
        assert status == 200
        reloaded = load_entry(alice.folder, alice.id)
        rec = reloaded.find(alice_lab_vcf)
        assert rec is not None and rec.origin == "generated"
        inv4 = _inventory(client, including_unlisted=True)
        assert inv4["version"] == rev_gen["version"]
        assert (
            _by_name(_people_by_name(inv4)["Carol"])["sample_VarQC.vcf.gz"]["origin"]
            == "generated"
        )


def test_2255_external_lab_file_in_empty_mygenomes_entry_stays_protected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))

    shared_dir = mg_root / "Shared"
    ext_lab_vcf = _make_file(shared_dir / "sample_VarQC.vcf.gz", b"external-lab-vcf")
    alice = create_entry("Alice", "genome", mg_root)
    add_files(alice, [catalog_file(ext_lab_vcf, mg_root)])
    rec = alice.find(ext_lab_vcf)
    assert rec is not None
    rec.origin = "lab"
    alice.save()

    with _serve(
        tmp_path, [mg_root], browse_roots=[mg_root], allow_destructive=True
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        shared_person = _people_by_name(inv)["Shared"]
        vcf = _by_name(shared_person)["sample_VarQC.vcf.gz"]
        assert vcf["origin"] == "lab"

        status, preview = client.request(
            "GET", f"/library/people/{shared_person['id']}/removable-outputs"
        )
        assert status == 200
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
        assert ext_lab_vcf.exists()


def test_2255_reassigned_lab_file_with_job_lineage_stays_protected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))

    alice = create_entry("Alice", "genome", mg_root)
    lab_vcf = _make_file(alice.folder / "sample_VarQC.vcf.gz", b"lab-varqc-with-job")
    add_files(alice, [catalog_file(lab_vcf, mg_root)])
    alice_rec = alice.find(lab_vcf)
    assert alice_rec is not None
    alice_rec.origin = "lab"
    alice.save()

    guard = PathGuard([mg_root], allow_destructive=True)
    browse_guard = PathGuard([mg_root])
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    reg = LibraryRegistry(state_dir / "library.json")
    try:
        output_ident = LibraryIdentity.from_stamp(lab_vcf, file_stamp(lab_vcf.lstat()))
        assert output_ident is not None
        source_ident = LibraryIdentity.from_stamp(
            _make_file(alice.folder / "alice.bam", b"source-bam"),
            file_stamp((alice.folder / "alice.bam").lstat()),
        )
        assert source_ident is not None

        def _fake_results(
            identities: Any,
        ) -> list[LibraryResult]:
            if output_ident in identities:
                return [
                    LibraryResult(
                        output=output_ident,
                        finished="2026-01-01T00:00:00Z",
                        job_id="job-1",
                        sources=(source_ident,),
                        complete_sources=True,
                        person_safe=True,
                        alignments=(),
                    )
                ]
            return []

        snap1 = reg.snapshot(
            guard, browse_guard, include_unlisted=True, results=_fake_results
        )
        alice_files = _by_name(_people_by_name(snap1)["Alice"])
        sel = alice_files["sample_VarQC.vcf.gz"]["selection"]
        receipt = reg.register(
            {
                "root": sel["root"],
                "path": sel["path"],
                "file_version": sel["file_version"],
                "name": "Bob",
                "version": snap1["version"],
            },
            guard,
            browse_guard,
        )

        # Snapshot under Bob must preserve Alice's explicit lab mark despite job lineage.
        snap2 = reg.snapshot(
            guard, browse_guard, include_unlisted=True, results=_fake_results
        )
        bob = _people_by_name(snap2)["Bob"]
        bob_vcf = _by_name(bob)["sample_VarQC.vcf.gz"]
        assert bob_vcf["origin"] == "lab"

        preview = reg.removable_outputs(
            receipt["person_id"], guard, browse_guard, results=_fake_results
        )
        assert preview["files"] == []

        with pytest.raises(RequestError) as err:
            reg.remove_person(
                receipt["person_id"],
                preview["version"],
                guard,
                browse_guard,
                delete_outputs=True,
                delete_file_ids=[bob_vcf["id"]],
                results=_fake_results,
            )
        assert (err.value.status, err.value.code) == (403, "lab_file_protected")
        assert lab_vcf.exists()
    finally:
        reg.close()


def test_2255_truncated_inventory_refuses_destructive_removal_and_protects_disk_sidecars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "genomes"
    eve = root / "Eve"
    gen_vcf_gz = _make_file(eve / "wgse" / "calls.vcf.gz", b"gen-vcf-gz")
    shared_csi = _make_file(eve / "wgse" / "calls.vcf.csi", b"lab-shared-csi")
    lab_vcf = _make_file(eve / "wgse" / "calls.vcf", b"lab-plain-vcf")
    extra_bam = _make_file(eve / "zz_extra.bam", b"extra-bam")

    # Force a deterministic scandir order so scan_library hits MAX_FILES after
    # indexing calls.vcf.gz and omits calls.vcf in the same directory.
    real_scandir = os.scandir

    class _OrderedScan:
        def __init__(self, path: os.PathLike[str] | str) -> None:
            self._inner = real_scandir(path)

        def __enter__(self) -> list[os.DirEntry[str]]:
            entries = list(self._inner.__enter__())
            entries.sort(
                key=lambda item: (
                    0 if item.name == "calls.vcf.gz" else 1,
                    item.name,
                )
            )
            return entries

        def __exit__(self, *args: Any) -> Any:
            return self._inner.__exit__(*args)

    monkeypatch.setattr(server_library, "MAX_FILES", 2)
    monkeypatch.setattr(os, "scandir", _OrderedScan)
    monkeypatch.setattr(os, "supports_fd", {*os.supports_fd, _OrderedScan})

    with _serve(
        tmp_path, [root], browse_roots=[root], allow_destructive=True
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        assert inv["truncated"] is True
        [person] = inv["people"]
        names = {item["name"] for item in person["files"]}
        assert "calls.vcf.gz" in names
        assert "calls.vcf" not in names

        # Preview marks destructive_allowed False on truncated inventory AND
        # omits calls.vcf.csi because calls.vcf still owns it on disk.
        status, preview = client.request(
            "GET", f"/library/people/{person['id']}/removable-outputs"
        )
        assert status == 200
        assert preview["destructive_allowed"] is False
        preview_by_name = {item["name"]: item for item in preview["files"]}
        assert "calls.vcf.gz" in preview_by_name
        assert preview_by_name["calls.vcf.gz"]["indexes"] == []

        # Destructive removal must fail closed with 409 library_truncated.
        status, denied = client.request(
            "POST",
            f"/library/people/{person['id']}/remove",
            {
                "version": preview["version"],
                "confirmed": True,
                "delete_outputs": True,
                "delete_file_ids": [preview_by_name["calls.vcf.gz"]["id"]],
            },
        )
        assert (status, denied["error"]["code"]) == (409, "library_truncated")
        assert gen_vcf_gz.exists() and lab_vcf.exists() and shared_csi.exists()
        assert extra_bam.exists()

        # Non-destructive removal of the person still works when truncated.
        status, removed = client.request(
            "POST",
            f"/library/people/{person['id']}/remove",
            {"version": inv["version"], "confirmed": True},
        )
        assert status == 200
        assert "deleted" not in removed
        assert gen_vcf_gz.exists() and lab_vcf.exists() and shared_csi.exists()


def test_2255_verified_indexes_and_delete_outputs_protect_unscanned_disk_owners(
    tmp_path: Path,
) -> None:
    root = tmp_path / "genomes"
    folder = root / "Frank" / "wgse"
    gen_vcf_gz = _make_file(folder / "calls.vcf.gz", b"gen-vcf-gz")
    gen_tbi = _make_file(folder / "calls.vcf.gz.tbi", b"gen-tbi")
    lab_vcf = _make_file(folder / "calls.vcf", b"lab-unscanned-vcf")
    shared_csi = _make_file(folder / "calls.vcf.csi", b"shared-csi")

    guard = PathGuard([root], allow_destructive=True)

    # Even with empty protected_keys (simulating a scan that omitted calls.vcf),
    # disk-owner verification protects calls.vcf.csi while allowing calls.vcf.gz.tbi.
    indexes = verified_indexes(gen_vcf_gz, guard)
    assert [item.path.name for item in indexes] == ["calls.vcf.gz.tbi"]

    gen_id = _id(gen_vcf_gz)
    deleted = delete_verified_outputs(
        [gen_id],
        {
            gen_id: {
                "id": gen_id,
                "name": "calls.vcf.gz",
                "kind": "VCF",
                "size_bytes": gen_vcf_gz.stat().st_size,
                "status": "ready",
                "origin": "generated",
            }
        },
        {gen_id: gen_vcf_gz},
        {gen_id: file_stamp(gen_vcf_gz.lstat())},
        guard,
    )
    assert {Path(item).name for item in deleted} == {
        "calls.vcf.gz",
        "calls.vcf.gz.tbi",
    }
    assert not gen_vcf_gz.exists() and not gen_tbi.exists()
    assert lab_vcf.exists() and shared_csi.exists()

    # When BOTH generated owners are deleted together, their shared .csi IS deleted once.
    both_vcf = _make_file(folder / "pair.vcf", b"gen-pair-vcf")
    both_gz = _make_file(folder / "pair.vcf.gz", b"gen-pair-gz")
    both_csi = _make_file(folder / "pair.vcf.csi", b"pair-shared-csi")
    id_a, id_b = _id(both_vcf), _id(both_gz)
    deleted_both = delete_verified_outputs(
        [id_a, id_b],
        {
            id_a: {
                "id": id_a,
                "name": "pair.vcf",
                "kind": "VCF",
                "size_bytes": both_vcf.stat().st_size,
                "status": "ready",
                "origin": "generated",
            },
            id_b: {
                "id": id_b,
                "name": "pair.vcf.gz",
                "kind": "VCF",
                "size_bytes": both_gz.stat().st_size,
                "status": "ready",
                "origin": "generated",
            },
        },
        {id_a: both_vcf, id_b: both_gz},
        {
            id_a: file_stamp(both_vcf.lstat()),
            id_b: file_stamp(both_gz.lstat()),
        },
        guard,
    )
    assert sorted(Path(item).name for item in deleted_both) == [
        "pair.vcf",
        "pair.vcf.csi",
        "pair.vcf.gz",
    ]
    assert not both_vcf.exists() and not both_gz.exists() and not both_csi.exists()


def test_2255_cross_person_batch_unlist_rolls_back_first_catalog_on_second_save_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))

    alice = create_entry("Alice", "genome", mg_root)
    assert alice.created
    alice_lab = _make_file(alice.folder / "alice_lab.bam", b"alice-lab-original")
    add_files(alice, [catalog_file(alice_lab, mg_root)])
    alice_rec = alice.find(alice_lab)
    assert alice_rec is not None
    alice_rec.origin = "lab"
    alice.save()

    bob = create_entry("Bob", "genome", mg_root)
    bob_bam = _make_file(bob.folder / "bob.bam", b"bob-lab-original")
    add_files(bob, [catalog_file(bob_bam, mg_root)])
    bob.save()

    alice_toml_before = alice.config_path.read_bytes()
    bob_toml_before = bob.config_path.read_bytes()
    reg_path = tmp_path / "state" / "library.json"

    with _serve(
        tmp_path, [mg_root], browse_roots=[mg_root], allow_destructive=True
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        people = _people_by_name(inv)
        alice_id = people["Alice"]["id"]
        alice_fid = _by_name(people["Alice"])["alice_lab.bam"]["id"]
        bob_fid = _by_name(people["Bob"])["bob.bam"]["id"]
        assert _by_name(people["Alice"])["alice_lab.bam"]["origin"] == "lab"
        reg_before = reg_path.read_text(encoding="utf-8") if reg_path.exists() else None

        # 1. Second catalog os.replace fails after first catalog already committed.
        real_replace = os.replace
        config_replaces = 0

        def _fail_second_replace(src: Any, dst: Any, **kwargs: Any) -> None:
            nonlocal config_replaces
            if Path(dst).name == GENOME_CONFIG_NAME:
                config_replaces += 1
                if config_replaces == 2:
                    raise OSError(errno.ENOSPC, "No space left on device")
            real_replace(src, dst, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(os, "replace", _fail_second_replace)
            status, err = client.request(
                "POST",
                "/library/files/visibility",
                {
                    "version": inv["version"],
                    "confirmed": True,
                    "listed": False,
                    "file_ids": [alice_fid, bob_fid],
                },
            )
        assert (status, err["error"]["code"]) == (500, "catalog_save_failed")
        assert config_replaces == 3  # Alice commit, Bob fail, Alice rollback
        assert alice.config_path.read_bytes() == alice_toml_before
        assert bob.config_path.read_bytes() == bob_toml_before
        assert list(alice.folder.glob(f".{GENOME_CONFIG_NAME}.*.tmp")) == []
        assert list(bob.folder.glob(f".{GENOME_CONFIG_NAME}.*.tmp")) == []
        reg_after = reg_path.read_text(encoding="utf-8") if reg_path.exists() else None
        assert reg_after == reg_before

        # Alice's explicitly lab-marked file in the created=True entry must NOT reappear as generated.
        after = _inventory(client, including_unlisted=True)
        after_people = _people_by_name(after)
        assert _by_name(after_people["Alice"])["alice_lab.bam"]["origin"] == "lab"
        assert after["unlisted"] == []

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
                "delete_file_ids": [alice_fid],
            },
        )
        assert (status, refused["error"]["code"]) == (403, "lab_file_protected")
        assert alice_lab.exists()

        # 2. Real read-only second folder fails during staging before touching Alice's TOML.
        if sys.platform != "win32" and os.geteuid() != 0:
            bob.folder.chmod(0o555)
            try:
                status, err = client.request(
                    "POST",
                    "/library/files/visibility",
                    {
                        "version": after["version"],
                        "confirmed": True,
                        "listed": False,
                        "file_ids": [alice_fid, bob_fid],
                    },
                )
                assert (status, err["error"]["code"]) == (500, "catalog_save_failed")
            finally:
                bob.folder.chmod(0o755)
            assert alice.config_path.read_bytes() == alice_toml_before
            assert bob.config_path.read_bytes() == bob_toml_before
            assert list(alice.folder.glob(f".{GENOME_CONFIG_NAME}.*.tmp")) == []


def test_2255_cross_person_restore_origin_registry_failure_and_legacy_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))

    alice = create_entry("Alice", "genome", mg_root)
    assert alice.created
    alice_lab = _make_file(alice.folder / "alice_lab.bam", b"alice-lab")
    add_files(alice, [catalog_file(alice_lab, mg_root)])
    alice_rec = alice.find(alice_lab)
    assert alice_rec is not None
    alice_rec.origin = "lab"
    alice.save()

    bob = create_entry("Bob", "genome", mg_root)
    bob_bam = _make_file(bob.folder / "bob.bam", b"bob-lab")
    add_files(bob, [catalog_file(bob_bam, mg_root)])
    bob_rec = bob.find(bob_bam)
    assert bob_rec is not None
    bob_rec.origin = "lab"
    bob.save()

    # Legacy folder without a pre-existing genome-config.toml.
    legacy_dir = mg_root / "Legacy"
    _make_file(legacy_dir / "legacy.bam", b"legacy-lab")
    legacy_cfg = legacy_dir / GENOME_CONFIG_NAME
    assert not legacy_cfg.exists()

    with _serve(
        tmp_path, [mg_root], browse_roots=[mg_root], allow_destructive=True
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        people = _people_by_name(inv)
        alice_fid = _by_name(people["Alice"])["alice_lab.bam"]["id"]
        bob_fid = _by_name(people["Bob"])["bob.bam"]["id"]
        legacy_fid = _by_name(people["Legacy"])["legacy.bam"]["id"]

        real_replace = os.replace

        def _make_fail_second() -> Any:
            calls = 0

            def _replace(src: Any, dst: Any, **kwargs: Any) -> None:
                nonlocal calls
                if Path(dst).name == GENOME_CONFIG_NAME:
                    calls += 1
                    if calls == 2:
                        raise OSError(errno.ENOSPC, "No space left on device")
                real_replace(src, dst, **kwargs)

            return _replace

        # 1. Batch origin toggle across Legacy (creates new TOML) + Bob (fails):
        #    rollback must unlink the newly created Legacy genome-config.toml.
        with monkeypatch.context() as mp:
            mp.setattr(os, "replace", _make_fail_second())
            status, err = client.request(
                "POST",
                "/library/files/origin",
                {
                    "version": inv["version"],
                    "file_ids": [legacy_fid, bob_fid],
                    "origin": "generated",
                },
            )
        assert (status, err["error"]["code"]) == (500, "catalog_save_failed")
        assert not legacy_cfg.exists()
        assert load_entry(bob.folder, bob.id).find(bob_bam).origin == "lab"  # type: ignore[union-attr]

        # 2. Registry write failure after BOTH Alice and Bob catalogs commit rolls back both TOMLs.
        alice_before = alice.config_path.read_bytes()
        bob_before = bob.config_path.read_bytes()

        def _fail_registry_write(path: Path, data: bytes) -> None:
            raise OSError(errno.ENOSPC, "No space left on device")

        with monkeypatch.context() as mp:
            mp.setattr(server_registry, "atomic_write", _fail_registry_write)
            status, _ = client.request(
                "POST",
                "/library/files/visibility",
                {
                    "version": inv["version"],
                    "confirmed": True,
                    "listed": False,
                    "file_ids": [alice_fid, bob_fid],
                },
            )
        assert status == 500
        assert alice.config_path.read_bytes() == alice_before
        assert bob.config_path.read_bytes() == bob_before
        assert (
            _by_name(
                _people_by_name(_inventory(client, including_unlisted=True))["Alice"]
            )["alice_lab.bam"]["origin"]
            == "lab"
        )

        # 3. Clean batch unlist succeeds; then batch restore failing on Bob rolls back Alice
        #    and keeps restore records intact so retrying restore succeeds completely.
        status, unlisted_rev = client.request(
            "POST",
            "/library/files/visibility",
            {
                "version": inv["version"],
                "confirmed": True,
                "listed": False,
                "file_ids": [alice_fid, bob_fid],
            },
        )
        assert status == 200
        alice_unlisted = alice.config_path.read_bytes()
        bob_unlisted = bob.config_path.read_bytes()

        with monkeypatch.context() as mp:
            mp.setattr(os, "replace", _make_fail_second())
            status, err = client.request(
                "POST",
                "/library/files/visibility",
                {
                    "version": unlisted_rev["version"],
                    "confirmed": True,
                    "listed": True,
                    "file_ids": [alice_fid, bob_fid],
                },
            )
        assert (status, err["error"]["code"]) == (500, "catalog_save_failed")
        assert alice.config_path.read_bytes() == alice_unlisted
        assert bob.config_path.read_bytes() == bob_unlisted

        # Retrying restore after disk space returns succeeds and preserves Alice's lab mark.
        status, restored_rev = client.request(
            "POST",
            "/library/files/visibility",
            {
                "version": unlisted_rev["version"],
                "confirmed": True,
                "listed": True,
                "file_ids": [alice_fid, bob_fid],
            },
        )
        assert status == 200
        final = _inventory(client, including_unlisted=True)
        assert final["version"] == restored_rev["version"]
        assert final["unlisted"] == []
        assert (
            _by_name(_people_by_name(final)["Alice"])["alice_lab.bam"]["origin"]
            == "lab"
        )
        reloaded_alice = load_entry(alice.folder, alice.id)
        restored_rec = reloaded_alice.find(alice_lab)
        assert restored_rec is not None and restored_rec.origin == "lab"


def test_2255_rollback_preserves_newer_concurrent_catalog_edit_and_reports_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))

    alice = create_entry("Alice", "genome", mg_root)
    alice_lab = _make_file(alice.folder / "alice_lab.bam", b"alice-lab")
    alice_cli_lab = _make_file(alice.folder / "cli_added.bam", b"cli-added-lab")
    add_files(alice, [catalog_file(alice_lab, mg_root)])
    alice_rec = alice.find(alice_lab)
    assert alice_rec is not None
    alice_rec.origin = "lab"
    alice.save()

    bob = create_entry("Bob", "genome", mg_root)
    bob_bam = _make_file(bob.folder / "bob.bam", b"bob-lab")
    add_files(bob, [catalog_file(bob_bam, mg_root)])
    bob.save()

    recovery_path = tmp_path / "state" / "library-catalog-recovery.json"

    with _serve(
        tmp_path, [mg_root], browse_roots=[mg_root], allow_destructive=True
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        people = _people_by_name(inv)
        alice_id = people["Alice"]["id"]
        alice_fid = _by_name(people["Alice"])["alice_lab.bam"]["id"]
        bob_fid = _by_name(people["Bob"])["bob.bam"]["id"]

        real_replace = os.replace
        config_replaces = 0

        def _concurrent_cli_edit_then_fail_bob(
            src: Any, dst: Any, **kwargs: Any
        ) -> None:
            nonlocal config_replaces
            if Path(dst).name == GENOME_CONFIG_NAME:
                config_replaces += 1
                if config_replaces == 2:
                    # Simulate a newer CLI edit landing on Alice after Alice committed.
                    cli_entry = load_entry(alice.folder, alice.id)
                    add_files(cli_entry, [catalog_file(alice_cli_lab, mg_root)])
                    cli_rec = cli_entry.find(alice_cli_lab)
                    assert cli_rec is not None
                    cli_rec.origin = "lab"
                    cli_entry.save()
                    raise OSError(errno.ENOSPC, "No space left on device")
            real_replace(src, dst, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(os, "replace", _concurrent_cli_edit_then_fail_bob)
            status, err = client.request(
                "POST",
                "/library/files/visibility",
                {
                    "version": inv["version"],
                    "confirmed": True,
                    "listed": False,
                    "file_ids": [alice_fid, bob_fid],
                },
            )
        assert (status, err["error"]["code"]) == (409, "catalog_rollback_conflict")

        # Newer CLI edit on Alice's catalog must be preserved, not overwritten.
        reloaded_alice = load_entry(alice.folder, alice.id)
        cli_rec_after = reloaded_alice.find(alice_cli_lab)
        assert cli_rec_after is not None and cli_rec_after.origin == "lab"
        assert list(alice.folder.glob(f".{GENOME_CONFIG_NAME}.*.bak.tmp")) != []
        assert recovery_path.exists()
        recovery_doc = json.loads(recovery_path.read_text(encoding="utf-8"))
        assert recovery_doc["status"] == "rollback_conflict"

        # Destructive removal is blocked while the conflict recovery record is pending.
        status, preview = client.request(
            "GET", f"/library/people/{alice_id}/removable-outputs"
        )
        assert status == 200
        assert preview["destructive_allowed"] is False

        status, denied = client.request(
            "POST",
            f"/library/people/{alice_id}/remove",
            {
                "version": preview["version"],
                "confirmed": True,
                "delete_outputs": True,
                "delete_file_ids": [alice_fid],
            },
        )
        assert (status, denied["error"]["code"]) == (409, "catalog_recovery_required")
        assert alice_lab.exists()

        # Recovery helper also refuses to overwrite Alice's newer CLI edit.
        with pytest.raises(RequestError) as rec_err:
            recover_catalog_transaction(recovery_path, PathGuard([mg_root]))
        assert (rec_err.value.status, rec_err.value.code) == (
            409,
            "catalog_rollback_conflict",
        )
        assert recovery_path.exists()


def test_2255_persistent_rollback_failure_persists_recovery_and_blocks_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))

    alice = create_entry("Alice", "genome", mg_root)
    assert alice.created
    alice_lab = _make_file(alice.folder / "alice_lab.bam", b"alice-lab-original")
    add_files(alice, [catalog_file(alice_lab, mg_root)])
    alice_rec = alice.find(alice_lab)
    assert alice_rec is not None
    alice_rec.origin = "lab"
    alice.save()

    bob = create_entry("Bob", "genome", mg_root)
    bob_bam = _make_file(bob.folder / "bob.bam", b"bob-lab-original")
    add_files(bob, [catalog_file(bob_bam, mg_root)])
    bob.save()

    alice_toml_before = alice.config_path.read_bytes()
    recovery_path = tmp_path / "state" / "library-catalog-recovery.json"

    with _serve(
        tmp_path, [mg_root], browse_roots=[mg_root], allow_destructive=True
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        people = _people_by_name(inv)
        alice_id = people["Alice"]["id"]
        alice_fid = _by_name(people["Alice"])["alice_lab.bam"]["id"]
        bob_fid = _by_name(people["Bob"])["bob.bam"]["id"]

        real_replace = os.replace
        config_replaces = 0

        def _fail_second_and_rollback(src: Any, dst: Any, **kwargs: Any) -> None:
            nonlocal config_replaces
            if Path(dst).name == GENOME_CONFIG_NAME:
                config_replaces += 1
                if config_replaces >= 2:
                    raise OSError(errno.ENOSPC, "No space left on device")
            real_replace(src, dst, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(os, "replace", _fail_second_and_rollback)
            status, err = client.request(
                "POST",
                "/library/files/visibility",
                {
                    "version": inv["version"],
                    "confirmed": True,
                    "listed": False,
                    "file_ids": [alice_fid, bob_fid],
                },
            )
        assert (status, err["error"]["code"]) == (500, "catalog_rollback_failed")
        assert config_replaces == 3
        assert recovery_path.exists()
        recovery_doc = json.loads(recovery_path.read_text(encoding="utf-8"))
        assert recovery_doc["status"] == "needs_recovery"
        assert list(alice.folder.glob(f".{GENOME_CONFIG_NAME}.*.bak.tmp")) != []

        # Even though Alice's unrolled-back created=True entry now omits alice_lab.bam,
        # destructive removal MUST be blocked until recovery completes.
        status, preview = client.request(
            "GET", f"/library/people/{alice_id}/removable-outputs"
        )
        assert status == 200
        assert preview["destructive_allowed"] is False

        status, denied = client.request(
            "POST",
            f"/library/people/{alice_id}/remove",
            {
                "version": preview["version"],
                "confirmed": True,
                "delete_outputs": True,
                "delete_file_ids": [alice_fid],
            },
        )
        assert (status, denied["error"]["code"]) == (409, "catalog_recovery_required")
        assert alice_lab.exists()

        # Further catalog edits also refuse while recovery is pending.
        after_fail = _inventory(client, including_unlisted=True)
        status, edit_denied = client.request(
            "POST",
            "/library/files/origin",
            {
                "version": after_fail["version"],
                "file_ids": [bob_fid],
                "origin": "generated",
            },
        )
        assert (status, edit_denied["error"]["code"]) == (
            409,
            "catalog_recovery_required",
        )

        # Once disk space returns, recovery restores Alice's backup and lab mark.
        assert recover_catalog_transaction(recovery_path, PathGuard([mg_root])) is True
        assert not recovery_path.exists()
        assert alice.config_path.read_bytes() == alice_toml_before
        assert list(alice.folder.glob(f".{GENOME_CONFIG_NAME}.*.bak.tmp")) == []

        recovered_inv = _inventory(client, including_unlisted=True)
        assert (
            _by_name(_people_by_name(recovered_inv)["Alice"])["alice_lab.bam"]["origin"]
            == "lab"
        )
        status, recovered_preview = client.request(
            "GET", f"/library/people/{alice_id}/removable-outputs"
        )
        assert status == 200
        assert recovered_preview["destructive_allowed"] is True
        assert recovered_preview["files"] == []


def test_2255_origin_edit_refused_when_source_catalog_is_outside_allowed_guard(
    tmp_path: Path,
) -> None:
    allowed_root = tmp_path / "allowed"
    browse_root = tmp_path / "browse_only"
    allowed_root.mkdir()
    browse_root.mkdir()

    _make_file(allowed_root / "Local" / "local.bam", b"local-lab-bam")
    source = create_entry("ExternalSource", "genome", browse_root)
    ext_vcf = _make_file(source.folder / "wgse" / "out.vcf.gz", b"ext-gen-vcf")
    add_files(source, [catalog_file(ext_vcf, browse_root)])
    ext_rec = source.find(ext_vcf)
    assert ext_rec is not None
    ext_rec.origin = "generated"
    source.save()
    source_toml_before = source.config_path.read_bytes()

    with _serve(
        tmp_path,
        [allowed_root],
        browse_roots=[allowed_root, browse_root],
        allow_destructive=True,
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        _, listing = client.request("GET", "/browse")
        browse_entry = next(
            item for item in listing["entries"] if item["name"] == "browse_only"
        )
        choice = _choice(client, browse_entry["root"], "ExternalSource/wgse/out.vcf.gz")
        status, reg = client.request(
            "POST",
            "/library/register",
            {**choice, "name": "Guest", "version": inv["version"]},
        )
        assert status == 200

        inv2 = _inventory(client, including_unlisted=True)
        assert inv2["version"] == reg["version"]
        guest_vcf = _by_name(_people_by_name(inv2)["Guest"])["out.vcf.gz"]
        assert guest_vcf["origin"] == "generated"

        # Source catalog is outside guard (writable roots): marking as Lab MUST fail closed.
        status, refused = client.request(
            "POST",
            "/library/files/origin",
            {
                "version": inv2["version"],
                "file_ids": [guest_vcf["id"]],
                "origin": "lab",
            },
        )
        assert (status, refused["error"]["code"]) == (403, "path_not_allowed")
        assert source.config_path.read_bytes() == source_toml_before

        inv3 = _inventory(client, including_unlisted=True)
        assert _by_name(_people_by_name(inv3)["Guest"])["out.vcf.gz"]["origin"] == (
            "generated"
        )


def test_2255_incomplete_provenance_discovery_caps_block_destructive_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Directory-count cap omits a catalog marking an external VarQC VCF as Lab.
    mg_root = tmp_path / "mg_dir_cap"
    shared_root = tmp_path / "shared_dir_cap"
    mg_root.mkdir()
    ext_vcf = _make_file(
        shared_root / "Shared" / "sample_VarQC.vcf.gz", b"external-varqc-lab"
    )
    for idx in range(500):
        (mg_root / f"A_Empty_{idx:03d}").mkdir()
    omitted = create_entry("Z_Omitted", "genome", mg_root)
    add_files(omitted, [catalog_file(ext_vcf, mg_root)])
    omitted_rec = omitted.find(ext_vcf)
    assert omitted_rec is not None
    omitted_rec.origin = "lab"
    omitted.save()

    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))
    with _serve(
        tmp_path / "s1",
        [shared_root, mg_root],
        browse_roots=[shared_root, mg_root],
        allow_destructive=True,
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        shared_person = _people_by_name(inv)["Shared"]
        vcf = _by_name(shared_person)["sample_VarQC.vcf.gz"]
        status, preview = client.request(
            "GET", f"/library/people/{shared_person['id']}/removable-outputs"
        )
        assert status == 200
        assert preview["destructive_allowed"] is False

        status, denied = client.request(
            "POST",
            f"/library/people/{shared_person['id']}/remove",
            {
                "version": preview["version"],
                "confirmed": True,
                "delete_outputs": True,
                "delete_file_ids": [vcf["id"]],
            },
        )
        assert (status, denied["error"]["code"]) == (409, "provenance_incomplete")
        assert ext_vcf.exists()

    # 2. Depth-3 cap omits a deeper catalog marking an external VarQC VCF as Lab.
    mg_deep = tmp_path / "mg_depth_cap"
    shared_deep = tmp_path / "shared_depth_cap"
    ext_vcf2 = _make_file(
        shared_deep / "Shared" / "sample_VarQC.vcf.gz", b"external-deep-varqc-lab"
    )
    deep_parent = mg_deep / "L1" / "L2" / "L3"
    deep_parent.mkdir(parents=True)
    deep_entry = create_entry("L4_Omitted", "genome", deep_parent)
    add_files(deep_entry, [catalog_file(ext_vcf2, deep_parent)])
    deep_rec = deep_entry.find(ext_vcf2)
    assert deep_rec is not None
    deep_rec.origin = "lab"
    deep_entry.save()

    monkeypatch.setitem(settings, "mygenomes_library", str(mg_deep))
    with _serve(
        tmp_path / "s2",
        [shared_deep, mg_deep],
        browse_roots=[shared_deep, mg_deep],
        allow_destructive=True,
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        shared_person = _people_by_name(inv)["Shared"]
        vcf = _by_name(shared_person)["sample_VarQC.vcf.gz"]
        status, preview = client.request(
            "GET", f"/library/people/{shared_person['id']}/removable-outputs"
        )
        assert status == 200
        assert preview["destructive_allowed"] is False

        status, denied = client.request(
            "POST",
            f"/library/people/{shared_person['id']}/remove",
            {
                "version": preview["version"],
                "confirmed": True,
                "delete_outputs": True,
                "delete_file_ids": [vcf["id"]],
            },
        )
        assert (status, denied["error"]["code"]) == (409, "provenance_incomplete")
        assert ext_vcf2.exists()

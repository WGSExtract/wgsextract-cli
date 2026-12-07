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
from wgsextract_cli.server import library_metadata as server_metadata
from wgsextract_cli.server import library_registry as server_registry
from wgsextract_cli.server.library import _id, file_stamp
from wgsextract_cli.server.library_catalog_io import save_catalog
from wgsextract_cli.server.library_catalog_sync import prepare_mygenomes_origins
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


def _make_lab_entry(
    name: str,
    lab_filename: str,
    mg_root: Path,
    *,
    extra_gen_rel: str | None = None,
) -> tuple[Any, Path]:
    entry = create_entry(name, "genome", mg_root)
    lab_file = _make_file(entry.folder / lab_filename, f"{name}-lab".encode())
    to_add = [catalog_file(lab_file, mg_root)]
    if extra_gen_rel is not None:
        gen_file = _make_file(entry.folder / extra_gen_rel, f"{name}-gen".encode())
        to_add.append(catalog_file(gen_file, mg_root))
    add_files(entry, to_add)
    rec = entry.find(lab_file)
    assert rec is not None
    rec.origin = "lab"
    entry.save()
    return entry, lab_file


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

    alice, alice_lab_vcf = _make_lab_entry(
        "Alice", "sample_VarQC.vcf.gz", mg_root, extra_gen_rel="wgse/alice_out.vcf.gz"
    )
    bob, _ = _make_lab_entry(
        "Bob", "bob.bam", mg_root, extra_gen_rel="wgse/bob_out.vcf.gz"
    )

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


def test_2255_batch_partial_failure_commits_per_person_reports_applied_and_keeps_lab_protected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))

    alice, alice_lab = _make_lab_entry(
        "Alice", "alice_lab.bam", mg_root, extra_gen_rel="wgse/alice_out.vcf.gz"
    )
    assert alice.created
    bob, _ = _make_lab_entry("Bob", "bob.bam", mg_root)
    carol, _ = _make_lab_entry("Carol", "carol.bam", mg_root)

    bob_toml_before = bob.config_path.read_bytes()
    carol_toml_before = carol.config_path.read_bytes()
    reg_path = tmp_path / "state" / "library.json"

    with _serve(
        tmp_path, [mg_root], browse_roots=[mg_root], allow_destructive=True
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        people = _people_by_name(inv)
        alice_id = people["Alice"]["id"]
        bob_id = people["Bob"]["id"]
        carol_id = people["Carol"]["id"]
        alice_fid = _by_name(people["Alice"])["alice_lab.bam"]["id"]
        bob_fid = _by_name(people["Bob"])["bob.bam"]["id"]
        carol_fid = _by_name(people["Carol"])["carol.bam"]["id"]

        real_replace = os.replace

        def _make_fail_second_catalog() -> Any:
            calls = 0

            def _replace(src: Any, dst: Any, **kwargs: Any) -> None:
                nonlocal calls
                if Path(dst).name == GENOME_CONFIG_NAME:
                    calls += 1
                    if calls == 2:
                        raise OSError(errno.ENOSPC, "No space left on device")
                real_replace(src, dst, **kwargs)

            return _replace

        # 1. Batch unlist across Alice, Bob, Carol where Bob's catalog save fails:
        #    Alice is cleanly applied to both catalog and registry; Bob and Carol
        #    are untouched; error names applied and unapplied people.
        with monkeypatch.context() as mp:
            mp.setattr(os, "replace", _make_fail_second_catalog())
            status, err = client.request(
                "POST",
                "/library/files/visibility",
                {
                    "version": inv["version"],
                    "confirmed": True,
                    "listed": False,
                    "file_ids": [alice_fid, bob_fid, carol_fid],
                },
            )
        assert (status, err["error"]["code"]) == (500, "catalog_save_failed")
        assert "Applied: Alice." in err["error"]["message"]
        assert "Not applied: Bob, Carol." in err["error"]["message"]
        assert bob.config_path.read_bytes() == bob_toml_before
        assert carol.config_path.read_bytes() == carol_toml_before
        assert list(alice.folder.glob(f".{GENOME_CONFIG_NAME}.*.tmp")) == []
        assert list(bob.folder.glob(f".{GENOME_CONFIG_NAME}.*.tmp")) == []
        assert not (tmp_path / "state" / "library-catalog-recovery.json").exists()

        after_partial = _inventory(client, including_unlisted=True)
        assert {item["name"] for item in after_partial["unlisted"]} == {"alice_lab.bam"}
        after_people = _people_by_name(after_partial)
        assert "alice_lab.bam" not in _by_name(after_people["Alice"])
        assert _by_name(after_people["Bob"])["bob.bam"]["origin"] == "lab"
        assert _by_name(after_people["Carol"])["carol.bam"]["origin"] == "lab"
        assert load_entry(alice.folder, alice.id).is_excluded(alice_lab)

        # No lab file became deletable for Alice, Bob, or Carol.
        for pid, expected_removable in (
            (alice_id, ["alice_out.vcf.gz"]),
            (bob_id, []),
            (carol_id, []),
        ):
            status, preview = client.request(
                "GET", f"/library/people/{pid}/removable-outputs"
            )
            assert status == 200
            assert preview["destructive_allowed"] is True
            assert [item["name"] for item in preview["files"]] == expected_removable

        # 2. Unlist Bob cleanly, then batch restore [Alice, Bob] where Bob fails:
        #    Alice is restored with her lab mark intact; Bob remains unlisted and retryable.
        status, bob_unlisted = client.request(
            "POST",
            "/library/files/visibility",
            {
                "version": after_partial["version"],
                "confirmed": True,
                "listed": False,
                "file_ids": [bob_fid],
            },
        )
        assert status == 200

        with monkeypatch.context() as mp:
            mp.setattr(os, "replace", _make_fail_second_catalog())
            status, err = client.request(
                "POST",
                "/library/files/visibility",
                {
                    "version": bob_unlisted["version"],
                    "confirmed": True,
                    "listed": True,
                    "file_ids": [alice_fid, bob_fid],
                },
            )
        assert (status, err["error"]["code"]) == (500, "catalog_save_failed")
        assert "Applied: Alice." in err["error"]["message"]
        assert "Not applied: Bob." in err["error"]["message"]

        mid_restore = _inventory(client, including_unlisted=True)
        assert {item["name"] for item in mid_restore["unlisted"]} == {"bob.bam"}
        assert (
            _by_name(_people_by_name(mid_restore)["Alice"])["alice_lab.bam"]["origin"]
            == "lab"
        )
        restored_alice_rec = load_entry(alice.folder, alice.id).find(alice_lab)
        assert restored_alice_rec is not None and restored_alice_rec.origin == "lab"

        # Retrying Bob's restore succeeds and preserves Bob's lab mark.
        status, bob_restored = client.request(
            "POST",
            "/library/files/visibility",
            {
                "version": mid_restore["version"],
                "confirmed": True,
                "listed": True,
                "file_ids": [bob_fid],
            },
        )
        assert status == 200
        restored_inv = _inventory(client, including_unlisted=True)
        assert restored_inv["version"] == bob_restored["version"]
        assert restored_inv["unlisted"] == []
        assert (
            _by_name(_people_by_name(restored_inv)["Bob"])["bob.bam"]["origin"] == "lab"
        )

        # 3. Batch origin toggle across [Alice, Bob] where Bob's save fails:
        #    Alice's origin is applied cleanly; Bob's catalog stays lab; error reports both.
        with monkeypatch.context() as mp:
            mp.setattr(os, "replace", _make_fail_second_catalog())
            status, err = client.request(
                "POST",
                "/library/files/origin",
                {
                    "version": restored_inv["version"],
                    "file_ids": [alice_fid, bob_fid],
                    "origin": "generated",
                },
            )
        assert (status, err["error"]["code"]) == (500, "catalog_save_failed")
        assert "Applied: Alice." in err["error"]["message"]
        assert "Not applied: Bob." in err["error"]["message"]
        after_origin_fail = _inventory(client, including_unlisted=True)
        assert (
            _by_name(_people_by_name(after_origin_fail)["Alice"])["alice_lab.bam"][
                "origin"
            ]
            == "generated"
        )
        assert (
            _by_name(_people_by_name(after_origin_fail)["Bob"])["bob.bam"]["origin"]
            == "lab"
        )

        # 4. Registry-side lab mark must never be removed if catalog write fails.
        reg_doc = json.loads(reg_path.read_text(encoding="utf-8"))
        reg_doc.setdefault("origins", {})[alice_fid] = "lab"
        reg_path.write_text(json.dumps(reg_doc), encoding="utf-8")
        # Restore Alice's catalog to lab first? No, test catalog failure while Alice
        # has registry.origins[alice_fid] = "lab" and catalog currently says "generated".
        inv_with_reg_lab = _inventory(client, including_unlisted=True)

        def _fail_all_catalog_replaces(src: Any, dst: Any, **kwargs: Any) -> None:
            if Path(dst).name == GENOME_CONFIG_NAME:
                raise OSError(errno.ENOSPC, "No space left on device")
            real_replace(src, dst, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(os, "replace", _fail_all_catalog_replaces)
            status, err = client.request(
                "POST",
                "/library/files/origin",
                {
                    "version": inv_with_reg_lab["version"],
                    "file_ids": [alice_fid],
                    "origin": "lab",
                },
            )
        assert (status, err["error"]["code"]) == (500, "catalog_save_failed")
        reg_after_fail = json.loads(reg_path.read_text(encoding="utf-8"))
        assert reg_after_fail["origins"][alice_fid] == "lab"

        # Mark Alice back to lab cleanly before testing registry-write failure on unlist.
        status, alice_lab_rev = client.request(
            "POST",
            "/library/files/origin",
            {
                "version": inv_with_reg_lab["version"],
                "file_ids": [alice_fid],
                "origin": "lab",
            },
        )
        assert status == 200
        assert alice_fid not in json.loads(reg_path.read_text(encoding="utf-8")).get(
            "origins", {}
        )

        # 5. If library.json write fails AFTER alice/genome-config.toml removes
        #    alice_lab.bam during unlist, alice_lab.bam (now in `excluded`) must still
        #    stay protected as `lab` and refuse deletion.
        def _fail_registry_write(path: Path, data: bytes) -> None:
            raise OSError(errno.ENOSPC, "No space left on device")

        with monkeypatch.context() as mp:
            mp.setattr(server_registry, "atomic_write", _fail_registry_write)
            status, err = client.request(
                "POST",
                "/library/files/visibility",
                {
                    "version": alice_lab_rev["version"],
                    "confirmed": True,
                    "listed": False,
                    "file_ids": [alice_fid],
                },
            )
        assert (status, err["error"]["code"]) == (500, "registry_save_failed")

        after_reg_fail = _inventory(client, including_unlisted=True)
        alice_after_reg_fail = _by_name(_people_by_name(after_reg_fail)["Alice"])
        assert alice_after_reg_fail["alice_lab.bam"]["origin"] == "lab"

        status, preview = client.request(
            "GET", f"/library/people/{alice_id}/removable-outputs"
        )
        assert status == 200
        assert [item["name"] for item in preview["files"]] == ["alice_out.vcf.gz"]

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


def test_2255_catalog_stamp_captured_at_load_detects_concurrent_edit_before_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))

    alice, alice_lab = _make_lab_entry("Alice", "alice_lab.bam", mg_root)
    cli_added = _make_file(alice.folder / "cli_added.bam", b"cli-added-lab")

    guard = PathGuard([mg_root])

    # 1. Direct load -> concurrent CLI edit -> save must fail with 409 and keep CLI edit.
    prepared = prepare_mygenomes_origins(
        alice.folder, guard, [(alice_lab, "generated")]
    )
    assert prepared is not None

    cli_entry = load_entry(alice.folder, alice.id)
    add_files(cli_entry, [catalog_file(cli_added, mg_root)])
    cli_rec = cli_entry.find(cli_added)
    assert cli_rec is not None
    cli_rec.origin = "lab"
    cli_entry.save()

    with pytest.raises(RequestError) as conflict_err:
        save_catalog(prepared)
    assert (conflict_err.value.status, conflict_err.value.code) == (
        409,
        "library_changed",
    )
    reloaded = load_entry(alice.folder, alice.id)
    assert reloaded.find(cli_added) is not None
    reloaded_lab = reloaded.find(alice_lab)
    assert reloaded_lab is not None and reloaded_lab.origin == "lab"
    assert list(alice.folder.glob(f".{GENOME_CONFIG_NAME}.*.tmp")) == []

    # 2. Legacy folder with no catalog at load -> concurrent CLI creates catalog -> 409 conflict.
    legacy_dir = mg_root / "Legacy"
    legacy_bam = _make_file(legacy_dir / "legacy.bam", b"legacy-bam")
    prepared_legacy = prepare_mygenomes_origins(
        legacy_dir, guard, [(legacy_bam, "generated")]
    )
    assert prepared_legacy is not None
    assert prepared_legacy.expected_stamp is None

    cli_legacy = load_entry(legacy_dir, "Legacy")
    cli_legacy.first_tested = "2019"
    cli_legacy.save()

    with pytest.raises(RequestError) as legacy_err:
        save_catalog(prepared_legacy)
    assert (legacy_err.value.status, legacy_err.value.code) == (409, "library_changed")
    assert load_entry(legacy_dir, "Legacy").first_tested == "2019"

    # 3. HTTP request with concurrent edit landing between catalog load and save -> 409.
    cli_note_file = _make_file(alice.folder / "cli_second.bam", b"cli-second")
    real_save_catalog = server_metadata.save_catalog

    def _edit_before_save(item: Any) -> None:
        concurrent = load_entry(alice.folder, alice.id)
        add_files(concurrent, [catalog_file(cli_note_file, mg_root)])
        concurrent.save()
        real_save_catalog(item)

    with _serve(
        tmp_path, [mg_root], browse_roots=[mg_root], allow_destructive=True
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        alice_fid = _by_name(_people_by_name(inv)["Alice"])["alice_lab.bam"]["id"]
        with monkeypatch.context() as mp:
            mp.setattr(server_metadata, "save_catalog", _edit_before_save)
            status, err = client.request(
                "POST",
                "/library/files/origin",
                {
                    "version": inv["version"],
                    "file_ids": [alice_fid],
                    "origin": "generated",
                },
            )
        assert (status, err["error"]["code"]) == (409, "library_changed")
        reloaded_after_http = load_entry(alice.folder, alice.id)
        assert reloaded_after_http.find(cli_note_file) is not None
        after_lab = reloaded_after_http.find(alice_lab)
        assert after_lab is not None and after_lab.origin == "lab"
        assert list(alice.folder.glob(f".{GENOME_CONFIG_NAME}.*.tmp")) == []


def test_2255_unreadable_malformed_symlinked_or_oversized_catalog_blocks_destructive_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _assert_blocked(case_name: str, setup_broken: Any) -> None:
        case_dir = tmp_path / case_name
        mg_root = case_dir / "mygenomes"
        shared_root = case_dir / "shared"
        mg_root.mkdir(parents=True)
        ext_vcf = _make_file(
            shared_root / "Shared" / "sample_VarQC.vcf.gz", b"lab-varqc-vcf"
        )
        broken_dir = mg_root / "Z_Broken"
        broken_dir.mkdir(parents=True)
        cleanup = setup_broken(broken_dir, case_dir)
        monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))
        try:
            with _serve(
                case_dir / "state",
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
                assert (status, denied["error"]["code"]) == (
                    409,
                    "provenance_incomplete",
                )
                assert ext_vcf.exists()
        finally:
            if cleanup is not None:
                cleanup()

    # 1. Malformed TOML syntax error in another MyGenomes catalog.
    _assert_blocked(
        "malformed_toml",
        lambda broken_dir, _: (
            (broken_dir / GENOME_CONFIG_NAME).write_text(
                "[entry\nbroken = true\n", encoding="utf-8"
            )
            and None
        ),
    )

    # 2. Oversized genome-config.toml (> 1 MiB).
    _assert_blocked(
        "oversized_toml",
        lambda broken_dir, _: (
            (broken_dir / GENOME_CONFIG_NAME).write_bytes(b"#" * ((1 << 20) + 16))
            and None
        ),
    )

    # 3. Symlinked genome-config.toml (POSIX).
    if sys.platform != "win32":

        def _setup_symlink(broken_dir: Path, case_dir: Path) -> None:
            outside = _make_file(case_dir / "outside.toml", b'[entry]\nname = "Out"\n')
            os.symlink(outside, broken_dir / GENOME_CONFIG_NAME)

        _assert_blocked("symlink_toml", _setup_symlink)

    # 4. Unreadable genome-config.toml (chmod 000 on non-root POSIX).
    if sys.platform != "win32" and os.geteuid() != 0:

        def _setup_chmod(broken_dir: Path, _: Path) -> Any:
            cfg = broken_dir / GENOME_CONFIG_NAME
            cfg.write_text('[entry]\nname = "Secret"\n', encoding="utf-8")
            cfg.chmod(0o000)
            return lambda: cfg.chmod(0o600)

        _assert_blocked("chmod_000_toml", _setup_chmod)

    # 5. Person's OWN malformed genome-config.toml also marks discovery incomplete.
    own_dir = tmp_path / "own_malformed"
    own_mg = own_dir / "mygenomes"
    own_person_dir = own_mg / "Dan"
    own_vcf = _make_file(own_person_dir / "wgse" / "dan_out.vcf.gz", b"dan-vcf")
    (own_person_dir / GENOME_CONFIG_NAME).write_text("files = true\n", encoding="utf-8")
    monkeypatch.setitem(settings, "mygenomes_library", str(own_mg))
    with _serve(
        own_dir / "state", [own_mg], browse_roots=[own_mg], allow_destructive=True
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        dan = _people_by_name(inv)["Dan"]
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
        assert own_vcf.exists()


def test_2255_legacy_folder_with_deep_output_subdirs_still_allows_destructive_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mg_root = tmp_path / "mygenomes"
    legacy_dir = mg_root / "Legacy"
    lab_bam = _make_file(legacy_dir / "legacy.bam", b"legacy-lab-bam")
    deep_out = _make_file(
        legacy_dir / "wgse" / "run1" / "x" / "deep.vcf.gz", b"deep-gen-vcf"
    )
    gen_out = _make_file(legacy_dir / "wgse" / "removable.vcf.gz", b"gen-vcf")
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))

    with _serve(
        tmp_path / "state", [mg_root], browse_roots=[mg_root], allow_destructive=True
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        legacy = _people_by_name(inv)["Legacy"]
        status, preview = client.request(
            "GET", f"/library/people/{legacy['id']}/removable-outputs"
        )
        assert status == 200
        assert preview["destructive_allowed"] is True
        removable = {item["name"]: item for item in preview["files"]}
        assert "removable.vcf.gz" in removable

        status, removed = client.request(
            "POST",
            f"/library/people/{legacy['id']}/remove",
            {
                "version": preview["version"],
                "confirmed": True,
                "delete_outputs": True,
                "delete_file_ids": [removable["removable.vcf.gz"]["id"]],
            },
        )
        assert status == 200
        assert not gen_out.exists()
        assert lab_bam.exists() and deep_out.exists()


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

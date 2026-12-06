"""HTTP endpoint tests for #2199: library person/file metadata, batch unlisting,
and symlink-safe confirmed deletion of generated outputs."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.server_helpers import _serve
from tests.test_server_library import _inventory
from wgsextract_cli.core.genome_library import GENOME_CONFIG_NAME
from wgsextract_cli.core.mygenomes.catalog import create_entry, load_entry
from wgsextract_cli.core.mygenomes.plan import add_files, catalog_file
from wgsextract_cli.server.library_metadata import (
    delete_verified_outputs,
    unlink_verified_file,
    verify_regular_file_in_root,
)
from wgsextract_cli.server.operations import PathGuard, RequestError


def _make_file(path: Path, data: bytes = b"synthetic") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _by_name(person: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["name"]: item for item in person["files"]}


def test_2199_first_tested_primary_origin_and_batch_unlist_roundtrip(
    tmp_path: Path,
) -> None:
    root = tmp_path / "genomes"
    alice = root / "Alice"
    _make_file(alice / "a1.cram", b"cram-1")
    _make_file(alice / "a2.bam", b"bam-2")
    _make_file(alice / "calls.vcf.gz", b"vcf-1")
    _make_file(alice / "reads_R1.fastq.gz", b"fq-1")
    _make_file(alice / "wgse" / "derived.vcf.gz", b"derived")
    _make_file(alice / "kit.raw", b"raw-chip")

    with _serve(tmp_path, [root], browse_roots=[root]) as client:
        inv = _inventory(client, including_unlisted=True)
        [person] = inv["people"]
        files = _by_name(person)

        # Default origin classification: wgse/ output is generated, lab files are lab.
        assert files["a1.cram"]["origin"] == "lab"
        assert files["derived.vcf.gz"]["origin"] == "generated"

        # Save first_tested metadata (and reject control characters / oversized values).
        status, _ = client.request(
            "POST",
            f"/library/people/{person['id']}",
            {
                "version": inv["version"],
                "name": "Alice Smith",
                "note": "Index case",
                "relationship": "Self",
                "first_tested": "2021\n06",
            },
        )
        assert status == 400
        status, updated = client.request(
            "POST",
            f"/library/people/{person['id']}",
            {
                "version": inv["version"],
                "name": "Alice Smith",
                "note": "Index case",
                "relationship": "Self",
                "first_tested": "2021-06",
            },
        )
        assert status == 200
        inv = _inventory(client, including_unlisted=True)
        assert inv["version"] == updated["version"]
        assert inv["people"][0]["first_tested"] == "2021-06"
        # External folder must not gain a genome-config.toml.
        assert not (alice / GENOME_CONFIG_NAME).exists()

        # Primary selection per slot (alignment + VCF independent, RAW rejected).
        status, _ = client.request(
            "POST",
            f"/library/people/{person['id']}/primary",
            {"version": inv["version"], "file_id": files["kit.raw"]["id"]},
        )
        assert status == 400

        status, rev = client.request(
            "POST",
            f"/library/people/{person['id']}/primary",
            {"version": inv["version"], "file_id": files["a1.cram"]["id"]},
        )
        assert status == 200
        status, rev = client.request(
            "POST",
            f"/library/people/{person['id']}/primary",
            {"version": rev["version"], "file_id": files["calls.vcf.gz"]["id"]},
        )
        assert status == 200
        inv = _inventory(client, including_unlisted=True)
        files = _by_name(inv["people"][0])
        assert files["a1.cram"].get("primary") is True
        assert files["a2.bam"].get("primary") is None
        assert files["calls.vcf.gz"].get("primary") is True

        # Switching primary alignment replaces only the alignment slot.
        status, rev = client.request(
            "POST",
            f"/library/people/{person['id']}/primary",
            {"version": inv["version"], "file_id": files["a2.bam"]["id"]},
        )
        assert status == 200
        inv = _inventory(client, including_unlisted=True)
        files = _by_name(inv["people"][0])
        assert files["a1.cram"].get("primary") is None
        assert files["a2.bam"].get("primary") is True
        assert files["calls.vcf.gz"].get("primary") is True

        # Toggle origin: mark a1.cram generated, derived.vcf.gz lab.
        status, rev = client.request(
            "POST",
            "/library/files/origin",
            {
                "version": inv["version"],
                "file_ids": [files["a1.cram"]["id"]],
                "origin": "generated",
            },
        )
        assert status == 200
        status, rev = client.request(
            "POST",
            "/library/files/origin",
            {
                "version": rev["version"],
                "file_ids": [files["derived.vcf.gz"]["id"]],
                "origin": "lab",
            },
        )
        assert status == 200
        inv = _inventory(client, including_unlisted=True)
        files = _by_name(inv["people"][0])
        assert files["a1.cram"]["origin"] == "generated"
        assert files["derived.vcf.gz"]["origin"] == "lab"

        # Batch unlist multiple files without deleting them on disk.
        batch_ids = [files["a2.bam"]["id"], files["reads_R1.fastq.gz"]["id"]]
        status, _ = client.request(
            "POST",
            "/library/files/visibility",
            {
                "version": inv["version"],
                "confirmed": False,
                "listed": False,
                "file_ids": batch_ids,
            },
        )
        assert status == 400
        status, rev = client.request(
            "POST",
            "/library/files/visibility",
            {
                "version": inv["version"],
                "confirmed": True,
                "listed": False,
                "file_ids": batch_ids,
            },
        )
        assert status == 200
        inv = _inventory(client, including_unlisted=True)
        assert {item["name"] for item in inv["unlisted"]} == {
            "a2.bam",
            "reads_R1.fastq.gz",
        }
        assert (alice / "a2.bam").exists()
        assert (alice / "reads_R1.fastq.gz").exists()

        # Batch restore brings them back.
        status, rev = client.request(
            "POST",
            "/library/files/visibility",
            {
                "version": inv["version"],
                "confirmed": True,
                "listed": True,
                "file_ids": batch_ids,
            },
        )
        assert status == 200
        inv = _inventory(client, including_unlisted=True)
        assert inv["unlisted"] == []
        assert "a2.bam" in _by_name(inv["people"][0])

        # Clear first_tested.
        status, _ = client.request(
            "POST",
            f"/library/people/{person['id']}",
            {
                "version": inv["version"],
                "name": "Alice Smith",
                "note": "Index case",
                "relationship": "Self",
                "first_tested": "",
            },
        )
        assert status == 200
        inv = _inventory(client, including_unlisted=True)
        assert "first_tested" not in inv["people"][0]


def test_2199_mygenomes_entry_syncs_with_genome_config_toml(tmp_path: Path) -> None:
    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    entry = create_entry("Bob", "genome", mg_root)
    lab_bam = _make_file(entry.folder / "bob.bam", b"lab-bam")
    gen_vcf = _make_file(entry.folder / "bob_VarQC.vcf.gz", b"gen-vcf")
    add_files(
        entry,
        [
            catalog_file(lab_bam, mg_root),
            catalog_file(gen_vcf, mg_root),
        ],
    )
    entry.files[0].origin = "lab"
    entry.first_tested = "2020"
    entry.save()

    with _serve(tmp_path, [mg_root], browse_roots=[mg_root]) as client:
        inv = _inventory(client, including_unlisted=True)
        [person] = inv["people"]
        assert person["first_tested"] == "2020"
        files = _by_name(person)
        assert files["bob.bam"]["origin"] == "lab"
        assert files["bob_VarQC.vcf.gz"]["origin"] == "generated"
        assert files["bob.bam"].get("primary") is True

        # Update first_tested via HTTP -> synced to genome-config.toml.
        status, rev = client.request(
            "POST",
            f"/library/people/{person['id']}",
            {
                "version": inv["version"],
                "name": "Bob Jones",
                "note": "",
                "first_tested": "2022-03",
            },
        )
        assert status == 200
        reloaded = load_entry(entry.folder, entry.id)
        assert reloaded.name == "Bob Jones"
        assert reloaded.first_tested == "2022-03"

        # Toggle bob.bam to generated -> synced to genome-config.toml.
        status, rev = client.request(
            "POST",
            "/library/files/origin",
            {
                "version": rev["version"],
                "file_ids": [files["bob.bam"]["id"]],
                "origin": "generated",
            },
        )
        assert status == 200
        reloaded = load_entry(entry.folder, entry.id)
        assert reloaded.find(lab_bam) is not None
        assert reloaded.find(lab_bam).origin == "generated"  # type: ignore[union-attr]

        # Set primary VCF -> synced to genome-config.toml.
        status, rev = client.request(
            "POST",
            f"/library/people/{person['id']}/primary",
            {"version": rev["version"], "file_id": files["bob_VarQC.vcf.gz"]["id"]},
        )
        assert status == 200
        reloaded = load_entry(entry.folder, entry.id)
        assert reloaded.primary["vcf"].resolve() == gen_vcf.resolve()


def test_2199_remove_person_delete_outputs_respects_destructive_gate_and_lab_protection(
    tmp_path: Path,
) -> None:
    root = tmp_path / "genomes"
    carol = root / "Carol"
    lab_cram = _make_file(carol / "carol.cram", b"lab-original")
    lab_crai = _make_file(carol / "carol.cram.crai", b"lab-index")
    gen_vcf = _make_file(carol / "wgse" / "carol_calls.vcf.gz", b"generated-vcf")
    gen_tbi = _make_file(carol / "wgse" / "carol_calls.vcf.gz.tbi", b"generated-tbi")

    # 1. Server WITHOUT allow_destructive refuses output deletion.
    with _serve(
        tmp_path, [root], browse_roots=[root], allow_destructive=False
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        [person] = inv["people"]
        status, preview = client.request(
            "GET", f"/library/people/{person['id']}/removable-outputs"
        )
        assert status == 200
        assert preview["destructive_allowed"] is False
        assert [f["name"] for f in preview["files"]] == ["carol_calls.vcf.gz"]
        assert [Path(p).name for p in preview["files"][0]["indexes"]] == [
            "carol_calls.vcf.gz.tbi"
        ]

        status, denied = client.request(
            "POST",
            f"/library/people/{person['id']}/remove",
            {
                "version": preview["version"],
                "confirmed": True,
                "delete_outputs": True,
                "delete_file_ids": [preview["files"][0]["id"]],
            },
        )
        assert (status, denied["error"]["code"]) == (403, "destructive")
        assert gen_vcf.exists() and gen_tbi.exists() and lab_cram.exists()

    # 2. Server WITH allow_destructive refuses lab files atomically, then deletes confirmed generated outputs.
    with _serve(
        tmp_path, [root], browse_roots=[root], allow_destructive=True
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        [person] = inv["people"]
        files = _by_name(person)
        status, preview = client.request(
            "GET", f"/library/people/{person['id']}/removable-outputs"
        )
        assert status == 200
        assert preview["destructive_allowed"] is True
        assert [f["name"] for f in preview["files"]] == ["carol_calls.vcf.gz"]

        # Attempting to pass a lab file alongside a generated file must fail atomically (neither deleted).
        status, refused = client.request(
            "POST",
            f"/library/people/{person['id']}/remove",
            {
                "version": preview["version"],
                "confirmed": True,
                "delete_outputs": True,
                "delete_file_ids": [
                    files["carol_calls.vcf.gz"]["id"],
                    files["carol.cram"]["id"],
                ],
            },
        )
        assert (status, refused["error"]["code"]) == (403, "lab_file_protected")
        assert gen_vcf.exists() and gen_tbi.exists() and lab_cram.exists()

        # Confirmed deletion of ONLY generated outputs succeeds and keeps lab files intact.
        status, removed = client.request(
            "POST",
            f"/library/people/{person['id']}/remove",
            {
                "version": preview["version"],
                "confirmed": True,
                "delete_outputs": True,
                "delete_file_ids": [files["carol_calls.vcf.gz"]["id"]],
            },
        )
        assert status == 200
        assert {Path(p).name for p in removed["deleted"]} == {
            "carol_calls.vcf.gz",
            "carol_calls.vcf.gz.tbi",
        }
        assert not gen_vcf.exists()
        assert not gen_tbi.exists()
        assert lab_cram.exists() and lab_crai.exists()
        after = _inventory(client, including_unlisted=True)
        assert after["people"] == []
        assert [f["name"] for f in after["unassigned"]] == ["carol.cram"]


@pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX symlink creation does not require elevation"
)
def test_2199_symlink_escape_refused_for_files_dirs_sidecars_and_toctou(
    tmp_path: Path,
) -> None:
    root = tmp_path / "allowed"
    outside = tmp_path / "outside"
    person_dir = root / "Dana"
    wgse_dir = person_dir / "wgse"
    wgse_dir.mkdir(parents=True)
    outside.mkdir(parents=True)

    secret_file = _make_file(outside / "secret.vcf.gz", b"do-not-delete")
    secret_tbi = _make_file(outside / "secret.vcf.gz.tbi", b"do-not-delete-tbi")
    outside_sub = outside / "sub"
    outside_file = _make_file(outside_sub / "escaped.vcf.gz", b"do-not-delete-dir")

    # 1. Direct symlink file & symlinked directory inside allowed root: rejected by low-level guards.
    link_file = wgse_dir / "link.vcf.gz"
    os.symlink(secret_file, link_file)
    link_dir = person_dir / "wgse_link"
    os.symlink(outside_sub, link_dir)

    guard = PathGuard([root], allow_destructive=True)
    with pytest.raises(RequestError) as file_err:
        verify_regular_file_in_root(link_file, guard)
    assert (file_err.value.status, file_err.value.code) == (403, "path_not_allowed")

    with pytest.raises(RequestError) as dir_err:
        verify_regular_file_in_root(link_dir / "escaped.vcf.gz", guard)
    assert (dir_err.value.status, dir_err.value.code) == (403, "path_not_allowed")

    with pytest.raises(RequestError) as out_err:
        verify_regular_file_in_root(secret_file, guard)
    assert (out_err.value.status, out_err.value.code) == (403, "path_not_allowed")

    # Also verify delete_verified_outputs refuses a symlink directly.
    with pytest.raises(RequestError) as del_err:
        delete_verified_outputs(
            ["a" * 64],
            {
                "a" * 64: {
                    "id": "a" * 64,
                    "name": "link.vcf.gz",
                    "kind": "VCF",
                    "size_bytes": 13,
                    "status": "ready",
                    "origin": "generated",
                }
            },
            {"a" * 64: link_file},
            {"a" * 64: (0, 0, 0, 0, 0)},
            guard,
        )
    assert (del_err.value.status, del_err.value.code) == (403, "path_not_allowed")
    assert secret_file.exists() and outside_file.exists()

    # 2. HTTP endpoint test: symlinked sidecar is excluded and never followed/deleted,
    #    and TOCTOU swap of a generated output to a symlink refuses without deleting outside target.
    real_out = _make_file(wgse_dir / "real_out.vcf.gz", b"real-output")
    symlink_sidecar = wgse_dir / "real_out.vcf.gz.tbi"
    os.symlink(secret_tbi, symlink_sidecar)
    swap_out = _make_file(wgse_dir / "swap_out.vcf.gz", b"to-be-swapped")

    with _serve(
        tmp_path, [root], browse_roots=[root], allow_destructive=True
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        [person] = inv["people"]
        status, preview = client.request(
            "GET", f"/library/people/{person['id']}/removable-outputs"
        )
        assert status == 200
        preview_by_name = {f["name"]: f for f in preview["files"]}
        # Symlink file and symlinked dir file must NOT appear in preview.
        assert set(preview_by_name) == {"real_out.vcf.gz", "swap_out.vcf.gz"}
        # Symlinked index sidecar must NOT appear in preview indexes.
        assert preview_by_name["real_out.vcf.gz"]["indexes"] == []

        # Swap swap_out.vcf.gz to a symlink pointing outside allowed root before POST /remove.
        swap_out.unlink()
        os.symlink(secret_file, swap_out)
        status, reply = client.request(
            "POST",
            f"/library/people/{person['id']}/remove",
            {
                "version": preview["version"],
                "confirmed": True,
                "delete_outputs": True,
                "delete_file_ids": [preview_by_name["swap_out.vcf.gz"]["id"]],
            },
        )
        assert status in (403, 409)
        assert secret_file.exists()

        # Also test direct unlink_verified_file TOCTOU swap: verified regular file turned into symlink.
        verified_real = verify_regular_file_in_root(real_out, guard)
        real_out.unlink()
        os.symlink(secret_file, real_out)
        with pytest.raises(RequestError) as toctou_err:
            unlink_verified_file(verified_real, guard)
        assert (toctou_err.value.status, toctou_err.value.code) == (
            403,
            "path_not_allowed",
        )
        assert secret_file.exists() and secret_tbi.exists()

        # Restore real_out as regular file and confirm deleting it leaves symlinked sidecar target untouched.
        real_out.unlink()
        real_out.write_bytes(b"real-output-2")
        status, preview2 = client.request(
            "GET", f"/library/people/{person['id']}/removable-outputs"
        )
        assert status == 200
        real_entry = next(
            f for f in preview2["files"] if f["name"] == "real_out.vcf.gz"
        )
        assert real_entry["indexes"] == []
        status, done = client.request(
            "POST",
            f"/library/people/{person['id']}/remove",
            {
                "version": preview2["version"],
                "confirmed": True,
                "delete_outputs": True,
                "delete_file_ids": [real_entry["id"]],
            },
        )
        assert status == 200
        assert [Path(p).name for p in done["deleted"]] == ["real_out.vcf.gz"]
        assert not real_out.exists()
        assert secret_tbi.exists() and secret_file.exists() and outside_file.exists()

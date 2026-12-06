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
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.genome_library import GENOME_CONFIG_NAME
from wgsextract_cli.core.mygenomes.catalog import create_entry, load_entry
from wgsextract_cli.core.mygenomes.library import entry_files
from wgsextract_cli.core.mygenomes.plan import add_files, catalog_file
from wgsextract_cli.server.library_metadata import (
    _save_mygenomes_entry,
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


@pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX symlink creation does not require elevation"
)
def test_2199_unsafe_genome_config_symlink_not_loaded_or_overwritten_in_mygenomes_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mg_root = tmp_path / "mygenomes"
    outside = tmp_path / "outside"
    mallory = mg_root / "Mallory"
    dangling_dir = mg_root / "Dangling"
    legacy_dir = mg_root / "Legacy"
    outside.mkdir(parents=True)
    _make_file(mallory / "m.bam", b"mallory-bam")
    _make_file(dangling_dir / "d.bam", b"dangling-bam")
    _make_file(legacy_dir / "l.bam", b"legacy-bam")

    secret_toml = outside / "secret.toml"
    original_secret = '[entry]\nname = "Secret"\nfirst_tested = "1999"\n'
    secret_toml.write_text(original_secret, encoding="utf-8")
    os.symlink(secret_toml, mallory / GENOME_CONFIG_NAME)

    missing_outside = outside / "must_not_create.toml"
    os.symlink(missing_outside, dangling_dir / GENOME_CONFIG_NAME)

    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))

    guard = PathGuard([mg_root])
    fake_entry = load_entry(legacy_dir, "Mallory")
    fake_entry.folder = mallory
    with pytest.raises(RequestError) as save_err:
        _save_mygenomes_entry(fake_entry, guard)
    assert (save_err.value.status, save_err.value.code) == (403, "path_not_allowed")
    assert secret_toml.read_text(encoding="utf-8") == original_secret

    with _serve(tmp_path, [mg_root], browse_roots=[mg_root]) as client:
        inv = _inventory(client, including_unlisted=True)
        by_name = {person["name"]: person for person in inv["people"]}
        # Symlinked outside config must NEVER be loaded as an overlay.
        assert "first_tested" not in by_name["Mallory"]
        assert "first_tested" not in by_name["Dangling"]

        # Editing metadata on symlinked entries must NOT overwrite or create outside targets.
        status, rev = client.request(
            "POST",
            f"/library/people/{by_name['Mallory']['id']}",
            {
                "version": inv["version"],
                "name": "Mallory Updated",
                "note": "",
                "first_tested": "2024",
            },
        )
        assert status == 200
        assert secret_toml.read_text(encoding="utf-8") == original_secret
        assert (mallory / GENOME_CONFIG_NAME).is_symlink()

        status, rev = client.request(
            "POST",
            f"/library/people/{by_name['Dangling']['id']}",
            {
                "version": rev["version"],
                "name": "Dangling Updated",
                "note": "",
                "first_tested": "2024",
            },
        )
        assert status == 200
        assert not missing_outside.exists()
        assert (dangling_dir / GENOME_CONFIG_NAME).is_symlink()

        # A genuinely missing config in a legacy MyGenomes folder DOES write a regular file.
        status, _ = client.request(
            "POST",
            f"/library/people/{by_name['Legacy']['id']}",
            {
                "version": rev["version"],
                "name": "Legacy Updated",
                "note": "",
                "first_tested": "2023",
            },
        )
        assert status == 200
        legacy_cfg = legacy_dir / GENOME_CONFIG_NAME
        assert legacy_cfg.is_file() and not legacy_cfg.is_symlink()
        assert load_entry(legacy_dir, "Legacy").first_tested == "2023"


def test_2199_destructive_sidecar_discovery_format_valid_and_protects_lab_indexes(
    tmp_path: Path,
) -> None:
    root = tmp_path / "genomes"
    eve = root / "Eve"
    # Lab BAM with short .bai index beside generated CRAM + .cram.crai.
    lab_bam = _make_file(eve / "sample.bam", b"lab-bam")
    lab_bai = _make_file(eve / "sample.bai", b"lab-bai")
    gen_cram = _make_file(eve / "sample.cram", b"gen-cram")
    gen_crai = _make_file(eve / "sample.cram.crai", b"gen-crai")
    # Lab VCF with .vcf.csi beside generated .vcf.gz + .vcf.gz.tbi.
    lab_vcf = _make_file(eve / "calls.vcf", b"lab-vcf")
    lab_csi = _make_file(eve / "calls.vcf.csi", b"lab-csi")
    gen_vcf_gz = _make_file(eve / "calls.vcf.gz", b"gen-vcf-gz")
    gen_tbi = _make_file(eve / "calls.vcf.gz.tbi", b"gen-tbi")

    with _serve(
        tmp_path, [root], browse_roots=[root], allow_destructive=True
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        [person] = inv["people"]
        files = _by_name(person)
        status, _ = client.request(
            "POST",
            "/library/files/origin",
            {
                "version": inv["version"],
                "file_ids": [files["sample.cram"]["id"], files["calls.vcf.gz"]["id"]],
                "origin": "generated",
            },
        )
        assert status == 200

        status, preview = client.request(
            "GET", f"/library/people/{person['id']}/removable-outputs"
        )
        assert status == 200
        by_name = {item["name"]: item for item in preview["files"]}
        assert [Path(p).name for p in by_name["sample.cram"]["indexes"]] == [
            "sample.cram.crai"
        ]
        assert [Path(p).name for p in by_name["calls.vcf.gz"]["indexes"]] == [
            "calls.vcf.gz.tbi"
        ]

        status, done = client.request(
            "POST",
            f"/library/people/{person['id']}/remove",
            {
                "version": preview["version"],
                "confirmed": True,
                "delete_outputs": True,
                "delete_file_ids": [
                    by_name["sample.cram"]["id"],
                    by_name["calls.vcf.gz"]["id"],
                ],
            },
        )
        assert status == 200
        assert {Path(p).name for p in done["deleted"]} == {
            "sample.cram",
            "sample.cram.crai",
            "calls.vcf.gz",
            "calls.vcf.gz.tbi",
        }
        assert not gen_cram.exists() and not gen_crai.exists()
        assert not gen_vcf_gz.exists() and not gen_tbi.exists()
        assert lab_bam.exists() and lab_bai.exists()
        assert lab_vcf.exists() and lab_csi.exists()


def test_2199_sidecar_created_or_modified_after_preview_rejected_before_unlink(
    tmp_path: Path,
) -> None:
    root = tmp_path / "genomes"
    frank = root / "Frank"
    _make_file(frank / "frank.bam", b"lab-bam")
    gen_vcf = _make_file(frank / "wgse" / "frank_out.vcf.gz", b"gen-vcf")
    sidecar = frank / "wgse" / "frank_out.vcf.gz.tbi"

    with _serve(
        tmp_path, [root], browse_roots=[root], allow_destructive=True
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        [person] = inv["people"]
        status, preview = client.request(
            "GET", f"/library/people/{person['id']}/removable-outputs"
        )
        assert status == 200
        gen_id = preview["files"][0]["id"]
        assert preview["files"][0]["indexes"] == []

        # Skipping preview by sending library["version"] must be rejected.
        status, skipped = client.request(
            "POST",
            f"/library/people/{person['id']}/remove",
            {
                "version": inv["version"],
                "confirmed": True,
                "delete_outputs": True,
                "delete_file_ids": [gen_id],
            },
        )
        assert (status, skipped["error"]["code"]) == (409, "library_changed")
        assert gen_vcf.exists()

        # Creating a sidecar after preview invalidates the preview token before unlinking anything.
        _make_file(sidecar, b"new-index-v1")
        status, created_err = client.request(
            "POST",
            f"/library/people/{person['id']}/remove",
            {
                "version": preview["version"],
                "confirmed": True,
                "delete_outputs": True,
                "delete_file_ids": [gen_id],
            },
        )
        assert (status, created_err["error"]["code"]) == (409, "library_changed")
        assert gen_vcf.exists() and sidecar.exists()

        # Fresh preview includes the sidecar; replacing the sidecar before confirm is rejected.
        status, preview2 = client.request(
            "GET", f"/library/people/{person['id']}/removable-outputs"
        )
        assert status == 200
        assert [Path(p).name for p in preview2["files"][0]["indexes"]] == [
            "frank_out.vcf.gz.tbi"
        ]
        sidecar.write_bytes(b"replaced-index-v2-longer")
        status, changed_err = client.request(
            "POST",
            f"/library/people/{person['id']}/remove",
            {
                "version": preview2["version"],
                "confirmed": True,
                "delete_outputs": True,
                "delete_file_ids": [gen_id],
            },
        )
        assert (status, changed_err["error"]["code"]) == (409, "library_changed")
        assert gen_vcf.exists() and sidecar.exists()

        # Re-previewing after the change succeeds cleanly.
        status, preview3 = client.request(
            "GET", f"/library/people/{person['id']}/removable-outputs"
        )
        assert status == 200
        status, done = client.request(
            "POST",
            f"/library/people/{person['id']}/remove",
            {
                "version": preview3["version"],
                "confirmed": True,
                "delete_outputs": True,
                "delete_file_ids": [gen_id],
            },
        )
        assert status == 200
        assert not gen_vcf.exists() and not sidecar.exists()


def test_2199_shared_sidecar_deduplicated_on_deletion(tmp_path: Path) -> None:
    root = tmp_path / "genomes"
    grace = root / "Grace"
    lab_bam = _make_file(grace / "grace.bam", b"lab-bam")
    gen_vcf = _make_file(grace / "wgse" / "x.vcf", b"plain-vcf")
    gen_vcf_gz = _make_file(grace / "wgse" / "x.vcf.gz", b"gz-vcf")
    shared_csi = _make_file(grace / "wgse" / "x.vcf.csi", b"shared-csi")

    with _serve(
        tmp_path, [root], browse_roots=[root], allow_destructive=True
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        [person] = inv["people"]
        status, preview = client.request(
            "GET", f"/library/people/{person['id']}/removable-outputs"
        )
        assert status == 200
        ids = [item["id"] for item in preview["files"]]
        assert {item["name"] for item in preview["files"]} == {"x.vcf", "x.vcf.gz"}

        status, done = client.request(
            "POST",
            f"/library/people/{person['id']}/remove",
            {
                "version": preview["version"],
                "confirmed": True,
                "delete_outputs": True,
                "delete_file_ids": ids,
            },
        )
        assert status == 200
        assert sorted(Path(p).name for p in done["deleted"]) == [
            "x.vcf",
            "x.vcf.csi",
            "x.vcf.gz",
        ]
        assert (
            not gen_vcf.exists() and not gen_vcf_gz.exists() and not shared_csi.exists()
        )
        assert lab_bam.exists()
        after = _inventory(client, including_unlisted=True)
        assert after["people"] == []


def test_2199_legacy_mygenomes_set_primary_preserves_lab_origin_and_paired_fastq(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mg_root = tmp_path / "mygenomes"
    legacy = mg_root / "Henry"
    lab_bam = _make_file(legacy / "henry.bam", b"legacy-lab-bam")
    a_r1 = _make_file(legacy / "pairA_R1.fastq.gz", b"a-r1")
    a_r2 = _make_file(legacy / "pairA_R2.fastq.gz", b"a-r2")
    b_r1 = _make_file(legacy / "pairB_R1.fastq.gz", b"b-r1")
    b_r2 = _make_file(legacy / "pairB_R2.fastq.gz", b"b-r2")
    single_fq = _make_file(legacy / "single.fastq.gz", b"single-fq")
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))

    with _serve(tmp_path, [mg_root], browse_roots=[mg_root]) as client:
        inv = _inventory(client, including_unlisted=True)
        [person] = inv["people"]
        files = _by_name(person)

        # Setting default on an uncatalogued legacy BAM preserves its implicit lab origin.
        status, rev = client.request(
            "POST",
            f"/library/people/{person['id']}/primary",
            {"version": inv["version"], "file_id": files["henry.bam"]["id"]},
        )
        assert status == 200
        inv = _inventory(client, including_unlisted=True)
        assert inv["version"] == rev["version"]
        assert _by_name(inv["people"][0])["henry.bam"]["origin"] == "lab"
        reloaded = load_entry(legacy, "Henry")
        bam_entry = reloaded.find(lab_bam)
        assert bam_entry is not None and bam_entry.origin == "lab"

        # Setting paired FASTQ A updates both R1 and R2 atomically.
        status, rev = client.request(
            "POST",
            f"/library/people/{person['id']}/primary",
            {
                "version": inv["version"],
                "file_id": files["pairA_R1.fastq.gz"]["id"],
                "mate_file_id": files["pairA_R2.fastq.gz"]["id"],
            },
        )
        assert status == 200
        reloaded = load_entry(legacy, "Henry")
        assert reloaded.primary["fastq_r1"].resolve() == a_r1.resolve()
        assert reloaded.primary["fastq_r2"].resolve() == a_r2.resolve()

        # Switching to pair B replaces BOTH mates (never leaves pair A's R2).
        status, rev = client.request(
            "POST",
            f"/library/people/{person['id']}/primary",
            {
                "version": rev["version"],
                "file_id": files["pairB_R1.fastq.gz"]["id"],
                "mate_file_id": files["pairB_R2.fastq.gz"]["id"],
            },
        )
        assert status == 200
        reloaded = load_entry(legacy, "Henry")
        assert reloaded.primary["fastq_r1"].resolve() == b_r1.resolve()
        assert reloaded.primary["fastq_r2"].resolve() == b_r2.resolve()
        inv = _inventory(client, including_unlisted=True)
        assert inv["version"] == rev["version"]
        cur = _by_name(inv["people"][0])
        assert cur["pairB_R1.fastq.gz"].get("primary") is True
        assert cur["pairB_R2.fastq.gz"].get("primary") is True
        assert cur["pairA_R1.fastq.gz"].get("primary") is None
        assert cur["pairA_R2.fastq.gz"].get("primary") is None

        # Switching to single-ended FASTQ clears old fastq_r2 in both registry and TOML.
        status, rev = client.request(
            "POST",
            f"/library/people/{person['id']}/primary",
            {"version": inv["version"], "file_id": files["single.fastq.gz"]["id"]},
        )
        assert status == 200
        reloaded = load_entry(legacy, "Henry")
        assert reloaded.primary["fastq_r1"].resolve() == single_fq.resolve()
        assert "fastq_r2" not in reloaded.primary
        inv = _inventory(client, including_unlisted=True)
        assert inv["version"] == rev["version"]
        cur = _by_name(inv["people"][0])
        assert cur["single.fastq.gz"].get("primary") is True
        assert cur["pairB_R2.fastq.gz"].get("primary") is None

        # Reject invalid mate_file_id pairings (e.g. two R1 files).
        status, _ = client.request(
            "POST",
            f"/library/people/{person['id']}/primary",
            {
                "version": inv["version"],
                "file_id": files["pairA_R1.fastq.gz"]["id"],
                "mate_file_id": files["pairB_R1.fastq.gz"]["id"],
            },
        )
        assert status == 400


def test_2199_unlist_primary_undo_and_restore_preserves_mygenomes_catalog_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))

    entry = create_entry("Irene", "genome", mg_root)
    lab_a = _make_file(entry.folder / "irene_a.bam", b"lab-alignment-a-larger")
    lab_b = _make_file(entry.folder / "irene_b.bam", b"lab-alignment-b")
    add_files(entry, [catalog_file(lab_a, mg_root), catalog_file(lab_b, mg_root)])
    for item in entry.files:
        item.origin = "lab"
    entry.set_primary("alignment", lab_a)
    entry.save()

    with _serve(tmp_path, [mg_root], browse_roots=[mg_root]) as client:
        inv = _inventory(client, including_unlisted=True)
        [person] = inv["people"]
        files = _by_name(person)
        assert files["irene_a.bam"].get("primary") is True
        assert files["irene_a.bam"]["origin"] == "lab"

        # Unlisting primary A promotes B to primary in TOML; receipt version must reflect B's new mark
        # so immediate Undo succeeds without 409 library_changed.
        status, unlist_rev = client.request(
            "POST",
            f"/library/files/{files['irene_a.bam']['id']}/visibility",
            {"version": inv["version"], "confirmed": True, "listed": False},
        )
        assert status == 200
        after_unlist = _inventory(client, including_unlisted=True)
        assert unlist_rev["version"] == after_unlist["version"]
        assert _by_name(after_unlist["people"][0])["irene_b.bam"].get("primary") is True

        # Verify CLI entry_files no longer lists irene_a.bam while unlisted.
        unlisted_views = {
            v.file.path.name: v for v in entry_files(load_entry(entry.folder, entry.id))
        }
        assert "irene_a.bam" not in unlisted_views

        # Immediate Undo using unlist_rev["version"] succeeds and reverses TOML edits + lab origin.
        status, restore_rev = client.request(
            "POST",
            f"/library/files/{files['irene_a.bam']['id']}/visibility",
            {"version": unlist_rev["version"], "confirmed": True, "listed": True},
        )
        assert status == 200
        after_restore = _inventory(client, including_unlisted=True)
        assert restore_rev["version"] == after_restore["version"]
        restored_files = _by_name(after_restore["people"][0])
        assert restored_files["irene_a.bam"]["origin"] == "lab"

        reloaded = load_entry(entry.folder, entry.id)
        assert not reloaded.is_excluded(lab_a)
        restored_record = reloaded.find(lab_a)
        assert restored_record is not None and restored_record.origin == "lab"
        cli_views = {v.file.path.name: v for v in entry_files(reloaded)}
        assert "irene_a.bam" in cli_views
        assert cli_views["irene_a.bam"].file.origin == "lab"

        # Restored lab file must NOT appear in removable generated outputs.
        status, preview = client.request(
            "GET", f"/library/people/{person['id']}/removable-outputs"
        )
        assert status == 200
        assert preview["files"] == []

"""HTTP endpoint tests for #2199: library person/file metadata, batch unlisting,
and symlink-safe confirmed deletion of generated outputs."""

from __future__ import annotations

import json
import os
import stat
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
from wgsextract_cli.core.mygenomes.plan import (
    add_files,
    catalog_file,
    set_entry_metadata,
    set_origin,
    set_primary,
)
from wgsextract_cli.core.sample_workspace import WORKSPACE_FILE
from wgsextract_cli.server.library import MAX_FILES
from wgsextract_cli.server.library_http import _validate_file_ids
from wgsextract_cli.server.library_metadata import (
    _load_mygenomes_entry,
    _save_mygenomes_entry,
)
from wgsextract_cli.server.operations import PathGuard, RequestError


def _make_file(path: Path, data: bytes = b"synthetic") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _by_name(person: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["name"]: item for item in person["files"]}


def _post_primary(
    client: Any, person_id: str, version: str, file_id: str, mate_id: str | None = None
) -> str:
    body: dict[str, Any] = {"version": version, "file_id": file_id}
    if mate_id is not None:
        body["mate_file_id"] = mate_id
    status, rev = client.request("POST", f"/library/people/{person_id}/primary", body)
    assert status == 200
    return str(rev["version"])


def _post_vis(client: Any, version: str, file_ids: list[str], *, listed: bool) -> str:
    if len(file_ids) == 1:
        url = f"/library/files/{file_ids[0]}/visibility"
        body: dict[str, Any] = {
            "version": version,
            "confirmed": True,
            "listed": listed,
        }
    else:
        url = "/library/files/visibility"
        body = {
            "version": version,
            "confirmed": True,
            "listed": listed,
            "file_ids": file_ids,
        }
    status, rev = client.request("POST", url, body)
    assert status == 200
    return str(rev["version"])


def _person_files(client: Any, person_id: str) -> dict[str, dict[str, Any]]:
    inv = _inventory(client, including_unlisted=True)
    return _by_name(next(p for p in inv["people"] if p["id"] == person_id))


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

        # Batch restore brings them back and restores a2.bam's primary alignment mark.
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
        restored = _by_name(inv["people"][0])
        assert "a2.bam" in restored
        assert restored["a2.bam"].get("primary") is True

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

        # Immediate Undo using unlist_rev["version"] succeeds and reverses TOML edits, lab origin, and primary slot.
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
        assert restored_files["irene_a.bam"].get("primary") is True
        assert restored_files["irene_b.bam"].get("primary") is None

        reloaded = load_entry(entry.folder, entry.id)
        assert not reloaded.is_excluded(lab_a)
        assert reloaded.primary["alignment"] == lab_a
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


def test_2199_nested_subfolder_under_mygenomes_entry_skips_toml_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))

    alice = create_entry("Alice", "genome", mg_root)
    _make_file(alice.folder / "123456" / "kit_a.bam", b"kit-a")
    carol_dir = mg_root / "Carol"
    _make_file(carol_dir / WORKSPACE_FILE, b"schema = 1\n")
    _make_file(carol_dir / "789012" / "kit_c.bam", b"kit-c")

    # Direct load/save into a nested folder under a marked ancestor is skipped/refused.
    guard = PathGuard([mg_root])
    for nested_dir, entry_id in (
        (alice.folder / "123456", "Alice/123456"),
        (carol_dir / "789012", "Carol/789012"),
    ):
        assert _load_mygenomes_entry(nested_dir, guard) is None
        nested_entry = load_entry(nested_dir, entry_id)
        with pytest.raises(RequestError) as save_err:
            _save_mygenomes_entry(nested_entry, guard)
        assert (save_err.value.status, save_err.value.code) == (403, "path_not_allowed")

    with _serve(tmp_path, [mg_root], browse_roots=[mg_root]) as client:
        inv = _inventory(client, including_unlisted=True)
        by_name = {person["name"]: person for person in inv["people"]}
        person = by_name["123456"]
        fid = person["files"][0]["id"]
        status, rev = client.request(
            "POST",
            f"/library/people/{person['id']}",
            {
                "version": inv["version"],
                "name": "123456",
                "note": "",
                "first_tested": "2024",
            },
        )
        assert status == 200
        status, rev = client.request(
            "POST",
            f"/library/people/{person['id']}/primary",
            {"version": rev["version"], "file_id": fid},
        )
        assert status == 200
        status, rev = client.request(
            "POST",
            "/library/files/origin",
            {"version": rev["version"], "file_ids": [fid], "origin": "generated"},
        )
        assert status == 200
        status, _ = client.request(
            "POST",
            f"/library/files/{fid}/visibility",
            {"version": rev["version"], "confirmed": True, "listed": False},
        )
        assert status == 200

    assert not (alice.folder / "123456" / GENOME_CONFIG_NAME).exists()
    assert not (carol_dir / "789012" / GENOME_CONFIG_NAME).exists()


@pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX file modes are not enforced on Windows"
)
def test_2199_mygenomes_config_save_preserves_file_mode_and_uses_private_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))

    private_entry = create_entry("Private", "genome", mg_root)
    _make_file(private_entry.folder / "p.bam", b"p")
    os.chmod(private_entry.config_path, 0o600)

    group_entry = create_entry("GroupRead", "genome", mg_root)
    _make_file(group_entry.folder / "g.bam", b"g")
    os.chmod(group_entry.config_path, 0o640)

    legacy_dir = mg_root / "NewLegacy"
    _make_file(legacy_dir / "n.bam", b"n")

    with _serve(tmp_path, [mg_root], browse_roots=[mg_root]) as client:
        inv = _inventory(client, including_unlisted=True)
        by_name = {person["name"]: person for person in inv["people"]}
        ver = inv["version"]
        for name in ("Private", "GroupRead", "NewLegacy"):
            status, rev = client.request(
                "POST",
                f"/library/people/{by_name[name]['id']}",
                {"version": ver, "name": name, "note": "", "first_tested": "2025"},
            )
            assert status == 200
            ver = rev["version"]

    assert stat.S_IMODE(private_entry.config_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(group_entry.config_path.stat().st_mode) == 0o640
    assert stat.S_IMODE((legacy_dir / GENOME_CONFIG_NAME).stat().st_mode) == 0o600


def test_2199_cli_mygenomes_origin_overrides_persisted_ui_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))

    entry = create_entry("Sam", "genome", mg_root)
    sam_bam = _make_file(entry.folder / "sam.bam", b"lab-bam")
    sam_vcf = _make_file(entry.folder / "sam_out.vcf.gz", b"gen-vcf")
    add_files(entry, [catalog_file(sam_bam, mg_root), catalog_file(sam_vcf, mg_root)])
    entry.files[0].origin = "lab"
    entry.files[1].origin = "generated"
    entry.save()

    with _serve(
        tmp_path, [mg_root], browse_roots=[mg_root], allow_destructive=True
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        [person] = inv["people"]
        files = _by_name(person)
        bam_id = files["sam.bam"]["id"]
        vcf_id = files["sam_out.vcf.gz"]["id"]

        # Mark sam.bam generated and sam_out.vcf.gz lab via UI.
        status, rev = client.request(
            "POST",
            "/library/files/origin",
            {"version": inv["version"], "file_ids": [bam_id], "origin": "generated"},
        )
        assert status == 200
        status, _ = client.request(
            "POST",
            "/library/files/origin",
            {"version": rev["version"], "file_ids": [vcf_id], "origin": "lab"},
        )
        assert status == 200

        # Also inject a stale persisted UI origin into library.json (simulating older state).
        reg_path = tmp_path / "state" / "library.json"
        reg_data = json.loads(reg_path.read_text(encoding="utf-8"))
        reg_data["origins"] = {bam_id: "generated", vcf_id: "lab"}
        reg_path.write_text(json.dumps(reg_data), encoding="utf-8")

        # CLI `mygenomes set` flips sam.bam back to lab and sam_out.vcf.gz to generated.
        reloaded = load_entry(entry.folder, entry.id)
        set_origin(reloaded, sam_bam, "lab", mg_root)
        set_origin(reloaded, sam_vcf, "generated", mg_root)
        reloaded.save()

        inv = _inventory(client, including_unlisted=True)
        cur = _by_name(inv["people"][0])
        assert cur["sam.bam"]["origin"] == "lab"
        assert cur["sam_out.vcf.gz"]["origin"] == "generated"

        # Preview must exclude the CLI-marked lab BAM and include only the generated VCF.
        status, preview = client.request(
            "GET", f"/library/people/{person['id']}/removable-outputs"
        )
        assert status == 200
        assert [f["name"] for f in preview["files"]] == ["sam_out.vcf.gz"]

        # Deletion must refuse sam.bam as lab_file_protected and leave it intact on disk.
        status, refused = client.request(
            "POST",
            f"/library/people/{person['id']}/remove",
            {
                "version": preview["version"],
                "confirmed": True,
                "delete_outputs": True,
                "delete_file_ids": [bam_id],
            },
        )
        assert (status, refused["error"]["code"]) == (403, "lab_file_protected")
        assert sam_bam.exists()


def test_2199_batch_requests_allow_more_than_500_files_up_to_inventory_limit(
    tmp_path: Path,
) -> None:
    ids_max = [f"{i:064x}" for i in range(MAX_FILES)]
    assert len(_validate_file_ids(ids_max)) == MAX_FILES
    with pytest.raises(RequestError) as over_err:
        _validate_file_ids([*ids_max, f"{MAX_FILES:064x}"])
    assert over_err.value.status == 400

    root = tmp_path / "genomes"
    many = root / "Many"
    lab_bam = _make_file(many / "many.bam", b"lab")
    for idx in range(505):
        _make_file(many / "wgse" / f"out_{idx:04d}.vcf.gz", b"v")

    with _serve(
        tmp_path, [root], browse_roots=[root], allow_destructive=True
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        [person] = inv["people"]
        gen_ids = [f["id"] for f in person["files"] if f["origin"] == "generated"]
        assert len(gen_ids) == 505

        status, rev = client.request(
            "POST",
            "/library/files/visibility",
            {
                "version": inv["version"],
                "confirmed": True,
                "listed": False,
                "file_ids": gen_ids,
            },
        )
        assert status == 200
        status, _ = client.request(
            "POST",
            "/library/files/visibility",
            {
                "version": rev["version"],
                "confirmed": True,
                "listed": True,
                "file_ids": gen_ids,
            },
        )
        assert status == 200

        status, preview = client.request(
            "GET", f"/library/people/{person['id']}/removable-outputs"
        )
        assert status == 200
        assert len(preview["files"]) == 505
        status, done = client.request(
            "POST",
            f"/library/people/{person['id']}/remove",
            {
                "version": preview["version"],
                "confirmed": True,
                "delete_outputs": True,
                "delete_file_ids": [f["id"] for f in preview["files"]],
            },
        )
        assert status == 200
        assert len(done["deleted"]) == 505
        assert lab_bam.exists()


def test_2199_malformed_genome_config_shape_is_skipped_in_library(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))

    healthy = create_entry("Healthy", "genome", mg_root)
    _make_file(healthy.folder / "h.bam", b"h")
    healthy.first_tested = "2021"
    healthy.save()

    broken_files = mg_root / "BrokenFiles"
    _make_file(broken_files / "b1.bam", b"b1")
    (broken_files / GENOME_CONFIG_NAME).write_text("files = true\n", encoding="utf-8")

    broken_entry = mg_root / "BrokenEntry"
    _make_file(broken_entry / "b2.bam", b"b2")
    (broken_entry / GENOME_CONFIG_NAME).write_text("entry = true\n", encoding="utf-8")

    broken_excl = mg_root / "BrokenExcluded"
    _make_file(broken_excl / "b3.bam", b"b3")
    (broken_excl / GENOME_CONFIG_NAME).write_text(
        "[entry]\nexcluded = true\n", encoding="utf-8"
    )

    with _serve(tmp_path, [mg_root], browse_roots=[mg_root]) as client:
        inv = _inventory(client, including_unlisted=True)
        by_name = {person["name"]: person for person in inv["people"]}
        assert set(by_name) == {
            "Healthy",
            "BrokenFiles",
            "BrokenEntry",
            "BrokenExcluded",
        }
        assert by_name["Healthy"]["first_tested"] == "2021"
        assert "first_tested" not in by_name["BrokenFiles"]

        # Editing a person with a malformed catalog still succeeds without overwriting it.
        status, _ = client.request(
            "POST",
            f"/library/people/{by_name['BrokenFiles']['id']}",
            {
                "version": inv["version"],
                "name": "BrokenFiles",
                "note": "still editable",
                "first_tested": "2023",
            },
        )
        assert status == 200
        assert (broken_files / GENOME_CONFIG_NAME).read_text(
            encoding="utf-8"
        ) == "files = true\n"


def test_2199_unlist_fastq_r1_undo_restores_consistent_pair_and_clears_missing_mate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))

    entry = create_entry("Nora", "genome", mg_root)
    a_r1 = _make_file(entry.folder / "pairA_R1.fastq.gz", b"a-r1-larger")
    a_r2 = _make_file(entry.folder / "pairA_R2.fastq.gz", b"a-r2-larger")
    b_r1 = _make_file(entry.folder / "pairB_R1.fastq.gz", b"b-r1")
    b_r2 = _make_file(entry.folder / "pairB_R2.fastq.gz", b"b-r2")
    add_files(
        entry,
        [
            catalog_file(a_r1, mg_root),
            catalog_file(a_r2, mg_root),
            catalog_file(b_r1, mg_root),
            catalog_file(b_r2, mg_root),
        ],
    )
    entry.set_primary("fastq_r1", a_r1)
    entry.set_primary("fastq_r2", a_r2)
    entry.save()

    with _serve(tmp_path, [mg_root], browse_roots=[mg_root]) as client:
        inv = _inventory(client, including_unlisted=True)
        files = _by_name(inv["people"][0])
        assert files["pairA_R1.fastq.gz"].get("primary") is True
        assert files["pairA_R2.fastq.gz"].get("primary") is True

        # Unlisting A_R1 promotes pair B in TOML; Undo restores BOTH A_R1 and A_R2.
        unlist_ver = _post_vis(
            client, inv["version"], [files["pairA_R1.fastq.gz"]["id"]], listed=False
        )
        reloaded = load_entry(entry.folder, entry.id)
        assert reloaded.primary["fastq_r1"] == b_r1
        assert reloaded.primary["fastq_r2"] == b_r2

        restore_ver = _post_vis(
            client, unlist_ver, [files["pairA_R1.fastq.gz"]["id"]], listed=True
        )
        reloaded = load_entry(entry.folder, entry.id)
        assert reloaded.primary["fastq_r1"] == a_r1
        assert reloaded.primary["fastq_r2"] == a_r2
        after = _inventory(client, including_unlisted=True)
        assert after["version"] == restore_ver
        cur = _by_name(after["people"][0])
        assert cur["pairA_R1.fastq.gz"].get("primary") is True
        assert cur["pairA_R2.fastq.gz"].get("primary") is True
        assert cur["pairB_R1.fastq.gz"].get("primary") is None
        assert cur["pairB_R2.fastq.gz"].get("primary") is None

        # If A_R2 is gone before Undo, restoring A_R1 clears fastq_r2 rather than keeping B_R2.
        _post_vis(
            client, after["version"], [cur["pairA_R1.fastq.gz"]["id"]], listed=False
        )
        a_r2.unlink()
        inv2 = _inventory(client, including_unlisted=True)
        _post_vis(
            client, inv2["version"], [cur["pairA_R1.fastq.gz"]["id"]], listed=True
        )
        reloaded = load_entry(entry.folder, entry.id)
        assert reloaded.primary["fastq_r1"] == a_r1
        assert "fastq_r2" not in reloaded.primary


def test_2199_user_chosen_default_after_unlist_survives_restore_toml_and_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mg_root, ext_root = tmp_path / "mygenomes", tmp_path / "external"
    mg_root.mkdir()
    ext_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))

    entry = create_entry("Omar", "genome", mg_root)
    a_bam = _make_file(entry.folder / "a.bam", b"bam-a-largest")
    b_bam = _make_file(entry.folder / "b.bam", b"bam-b-medium")
    c_bam = _make_file(entry.folder / "c.bam", b"bam-c")
    pa1 = _make_file(entry.folder / "pA_R1.fastq.gz", b"pa1-largest")
    pa2 = _make_file(entry.folder / "pA_R2.fastq.gz", b"pa2-largest")
    pb1 = _make_file(entry.folder / "pB_R1.fastq.gz", b"pb1-medium")
    pb2 = _make_file(entry.folder / "pB_R2.fastq.gz", b"pb2-medium")
    pc1 = _make_file(entry.folder / "pC_R1.fastq.gz", b"pc1")
    pc2 = _make_file(entry.folder / "pC_R2.fastq.gz", b"pc2")
    add_files(
        entry,
        [
            catalog_file(p, mg_root)
            for p in (a_bam, b_bam, c_bam, pa1, pa2, pb1, pb2, pc1, pc2)
        ],
    )
    entry.set_primary("alignment", a_bam)
    entry.set_primary("fastq_r1", pa1)
    entry.set_primary("fastq_r2", pa2)
    entry.save()

    ext_dir = ext_root / "Paula"
    for fname in (
        "r1.bam",
        "r2.bam",
        "xA_R1.fastq.gz",
        "xA_R2.fastq.gz",
        "xB_R1.fastq.gz",
        "xB_R2.fastq.gz",
    ):
        _make_file(ext_dir / fname, fname.encode())

    with _serve(
        tmp_path, [mg_root, ext_root], browse_roots=[mg_root, ext_root]
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        by_person = {p["name"]: p for p in inv["people"]}
        omar, paula = by_person["Omar"], by_person["Paula"]
        of, pf, ver = _by_name(omar), _by_name(paula), inv["version"]

        # TOML: unlist a.bam & pA_R1 (promotes b.bam & pB), user chooses c.bam & pC, restore old files.
        ver = _post_vis(
            client, ver, [of["a.bam"]["id"], of["pA_R1.fastq.gz"]["id"]], listed=False
        )
        ver = _post_primary(client, omar["id"], ver, of["c.bam"]["id"])
        ver = _post_primary(
            client,
            omar["id"],
            ver,
            of["pC_R1.fastq.gz"]["id"],
            of["pC_R2.fastq.gz"]["id"],
        )
        ver = _post_vis(
            client, ver, [of["a.bam"]["id"], of["pA_R1.fastq.gz"]["id"]], listed=True
        )
        reloaded = load_entry(entry.folder, entry.id)
        assert reloaded.primary["alignment"] == c_bam
        assert reloaded.primary["fastq_r1"] == pc1
        assert reloaded.primary["fastq_r2"] == pc2

        # Registry-only: paired Undo restores xA_R1/xA_R2; user-chosen r2.bam & xB survive restore.
        ver = _post_primary(client, paula["id"], ver, pf["r1.bam"]["id"])
        ver = _post_primary(
            client,
            paula["id"],
            ver,
            pf["xA_R1.fastq.gz"]["id"],
            pf["xA_R2.fastq.gz"]["id"],
        )
        ver = _post_vis(client, ver, [pf["xA_R1.fastq.gz"]["id"]], listed=False)
        assert (
            _person_files(client, paula["id"])["xA_R2.fastq.gz"].get("primary") is None
        )
        ver = _post_vis(client, ver, [pf["xA_R1.fastq.gz"]["id"]], listed=True)
        after_undo = _person_files(client, paula["id"])
        assert after_undo["xA_R1.fastq.gz"].get("primary") is True
        assert after_undo["xA_R2.fastq.gz"].get("primary") is True

        ver = _post_vis(
            client, ver, [pf["r1.bam"]["id"], pf["xA_R1.fastq.gz"]["id"]], listed=False
        )
        ver = _post_primary(client, paula["id"], ver, pf["r2.bam"]["id"])
        ver = _post_primary(
            client,
            paula["id"],
            ver,
            pf["xB_R1.fastq.gz"]["id"],
            pf["xB_R2.fastq.gz"]["id"],
        )
        _post_vis(
            client, ver, [pf["r1.bam"]["id"], pf["xA_R1.fastq.gz"]["id"]], listed=True
        )
        final = _person_files(client, paula["id"])
        assert final["r2.bam"].get("primary") is True
        assert final["r1.bam"].get("primary") is None
        assert final["xB_R1.fastq.gz"].get("primary") is True
        assert final["xB_R2.fastq.gz"].get("primary") is True
        assert final["xA_R1.fastq.gz"].get("primary") is None
        assert final["xA_R2.fastq.gz"].get("primary") is None


def test_2199_unexpandable_tilde_paths_in_toml_are_skipped_in_library(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))

    healthy = create_entry("Healthy", "genome", mg_root)
    _make_file(healthy.folder / "h.bam", b"h")
    healthy.first_tested = "2020"
    healthy.save()

    bad_primary = mg_root / "BadPrimary"
    _make_file(bad_primary / "p.bam", b"p")
    bad_primary_toml = 'alignment = "~nosuchuser_wgse_2199/p.bam"\n'
    (bad_primary / GENOME_CONFIG_NAME).write_text(bad_primary_toml, encoding="utf-8")

    bad_catalog = mg_root / "BadCatalog"
    _make_file(bad_catalog / "c.bam", b"c")
    bad_catalog_toml = (
        '[[files]]\npath = "~nosuchuser_wgse_2199/c.bam"\n'
        'role = "alignment"\norigin = "lab"\n'
    )
    (bad_catalog / GENOME_CONFIG_NAME).write_text(bad_catalog_toml, encoding="utf-8")

    with _serve(tmp_path, [mg_root], browse_roots=[mg_root]) as client:
        inv = _inventory(client, including_unlisted=True)
        by_name = {person["name"]: person for person in inv["people"]}
        assert set(by_name) == {"Healthy", "BadPrimary", "BadCatalog"}
        assert by_name["Healthy"]["first_tested"] == "2020"
        assert "first_tested" not in by_name["BadPrimary"]
        assert "first_tested" not in by_name["BadCatalog"]

        # Editing BadPrimary succeeds via registry fallback without overwriting its TOML.
        status, _ = client.request(
            "POST",
            f"/library/people/{by_name['BadPrimary']['id']}",
            {
                "version": inv["version"],
                "name": "BadPrimary",
                "note": "ok",
                "first_tested": "2024",
            },
        )
        assert status == 200
        assert (bad_primary / GENOME_CONFIG_NAME).read_text(
            encoding="utf-8"
        ) == bad_primary_toml


def test_2199_cli_first_tested_and_primary_override_ui_edits_after_toml_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))

    entry = create_entry("Quinn", "genome", mg_root)
    q_a = _make_file(entry.folder / "quinn_a.bam", b"bam-a")
    q_b = _make_file(entry.folder / "quinn_b.bam", b"bam-b")
    add_files(entry, [catalog_file(q_a, mg_root), catalog_file(q_b, mg_root)])
    entry.first_tested = "2020"
    entry.set_primary("alignment", q_a)
    entry.save()

    with _serve(tmp_path, [mg_root], browse_roots=[mg_root]) as client:
        inv = _inventory(client, including_unlisted=True)
        [person] = inv["people"]
        files = _by_name(person)

        # UI edits first_tested and primary alignment -> synced to TOML, registry overrides cleared.
        status, rev = client.request(
            "POST",
            f"/library/people/{person['id']}",
            {
                "version": inv["version"],
                "name": "Quinn",
                "note": "",
                "first_tested": "2022-03",
            },
        )
        assert status == 200
        status, ui_rev = client.request(
            "POST",
            f"/library/people/{person['id']}/primary",
            {"version": rev["version"], "file_id": files["quinn_a.bam"]["id"]},
        )
        assert status == 200

        reg_data = json.loads(
            (tmp_path / "state" / "library.json").read_text(encoding="utf-8")
        )
        person_reg = reg_data["people"].get(person["id"], {})
        assert "first_tested" not in person_reg
        assert "primary" not in person_reg

        # CLI changes first_tested and switches primary alignment to quinn_b.bam.
        reloaded = load_entry(entry.folder, entry.id)
        set_entry_metadata(reloaded, first_tested="2025")
        set_primary(reloaded, q_b, library=mg_root)
        reloaded.save()

        after_cli = _inventory(client, including_unlisted=True)
        assert after_cli["version"] != ui_rev["version"]
        assert after_cli["people"][0]["first_tested"] == "2025"
        cur = _by_name(after_cli["people"][0])
        assert cur["quinn_b.bam"].get("primary") is True
        assert cur["quinn_a.bam"].get("primary") is None

        # CLI clears first_tested and alignment primary -> UI reflects cleared values and new version.
        reloaded = load_entry(entry.folder, entry.id)
        set_entry_metadata(reloaded, first_tested="")
        reloaded.set_primary("alignment", None)
        reloaded.save()

        after_clear = _inventory(client, including_unlisted=True)
        assert after_clear["version"] != after_cli["version"]
        assert "first_tested" not in after_clear["people"][0]
        cur_clear = _by_name(after_clear["people"][0])
        assert cur_clear["quinn_a.bam"].get("primary") is None
        assert cur_clear["quinn_b.bam"].get("primary") is None

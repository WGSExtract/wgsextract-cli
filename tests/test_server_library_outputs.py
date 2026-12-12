"""HTTP and low-level tests for #2199: symlink-safe confirmed deletion of generated outputs."""

from __future__ import annotations

import contextlib
import errno
import json
import logging
import os
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.server_helpers import _serve
from tests.test_server_library import _inventory
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.file_lock import try_local_lock
from wgsextract_cli.core.genome_library import GENOME_CONFIG_NAME
from wgsextract_cli.core.mygenomes.catalog import create_entry, load_entry
from wgsextract_cli.core.mygenomes.plan import add_files, catalog_file
from wgsextract_cli.server import library_outputs
from wgsextract_cli.server.library import _id, file_stamp
from wgsextract_cli.server.library_outputs import (
    delete_verified_outputs,
    removable_outputs_plan,
    unlink_verified_file,
    verify_regular_file_in_root,
)
from wgsextract_cli.server.operations import PathGuard, RequestError
from wgsextract_cli.server.transport import LibraryFile


def _make_file(path: Path, data: bytes = b"synthetic") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _by_name(person: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["name"]: item for item in person["files"]}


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
        # Even a stale version must fail closed with 403 destructive before touching state.
        status, denied_stale = client.request(
            "POST",
            f"/library/people/{person['id']}/remove",
            {
                "version": "0" * 64,
                "confirmed": True,
                "delete_outputs": True,
                "delete_file_ids": [preview["files"][0]["id"]],
            },
        )
        assert (status, denied_stale["error"]["code"]) == (403, "destructive")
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


def test_2199_orphan_r2_primary_refused_and_paired_r2_sets_both_mates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))

    entry = create_entry("Helen", "genome", mg_root)
    a_r1 = _make_file(entry.folder / "pairA_R1.fastq.gz", b"a-r1")
    a_r2 = _make_file(entry.folder / "pairA_R2.fastq.gz", b"a-r2")
    b_r1 = _make_file(entry.folder / "pairB_R1.fastq.gz", b"b-r1")
    b_r2 = _make_file(entry.folder / "pairB_R2.fastq.gz", b"b-r2")
    add_files(entry, [catalog_file(p, mg_root) for p in (a_r1, a_r2, b_r1, b_r2)])
    entry.set_primary("fastq_r1", a_r1)
    entry.set_primary("fastq_r2", a_r2)
    entry.save()

    with _serve(tmp_path, [mg_root], browse_roots=[mg_root]) as client:
        inv = _inventory(client, including_unlisted=True)
        [person] = inv["people"]
        files = _by_name(person)

        # Mismatched R1/R2 pair (A_R1 + B_R2) is refused with 400.
        status, err = client.request(
            "POST",
            f"/library/people/{person['id']}/primary",
            {
                "version": inv["version"],
                "file_id": files["pairA_R1.fastq.gz"]["id"],
                "mate_file_id": files["pairB_R2.fastq.gz"]["id"],
            },
        )
        assert (status, err["error"]["code"]) == (400, "usage")

        # Selecting B_R2 when B_R1 is active sets BOTH B_R1 and B_R2 atomically.
        status, rev = client.request(
            "POST",
            f"/library/people/{person['id']}/primary",
            {
                "version": inv["version"],
                "file_id": files["pairB_R2.fastq.gz"]["id"],
            },
        )
        assert status == 200
        reloaded = load_entry(entry.folder, entry.id)
        assert reloaded.primary["fastq_r1"].resolve() == b_r1.resolve()
        assert reloaded.primary["fastq_r2"].resolve() == b_r2.resolve()

        # Switch back to pair A, then unlist B_R1 so B_R2 becomes a lone R2.
        status, rev = client.request(
            "POST",
            f"/library/people/{person['id']}/primary",
            {
                "version": rev["version"],
                "file_id": files["pairA_R1.fastq.gz"]["id"],
                "mate_file_id": files["pairA_R2.fastq.gz"]["id"],
            },
        )
        assert status == 200
        status, rev = client.request(
            "POST",
            f"/library/files/{files['pairB_R1.fastq.gz']['id']}/visibility",
            {"version": rev["version"], "confirmed": True, "listed": False},
        )
        assert status == 200

        # Selecting lone B_R2 must be refused and leave pair A intact in registry and TOML.
        status, orphan_err = client.request(
            "POST",
            f"/library/people/{person['id']}/primary",
            {
                "version": rev["version"],
                "file_id": files["pairB_R2.fastq.gz"]["id"],
            },
        )
        assert (status, orphan_err["error"]["code"]) == (400, "usage")
        reloaded = load_entry(entry.folder, entry.id)
        assert reloaded.primary["fastq_r1"].resolve() == a_r1.resolve()
        assert reloaded.primary["fastq_r2"].resolve() == a_r2.resolve()
        after = _inventory(client, including_unlisted=True)
        cur = _by_name(after["people"][0])
        assert cur["pairA_R1.fastq.gz"].get("primary") is True
        assert cur["pairA_R2.fastq.gz"].get("primary") is True
        assert cur["pairB_R2.fastq.gz"].get("primary") is None


def test_2199_removed_mygenomes_person_unassigned_file_origin_syncs_toml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))

    entry = create_entry("Ivan", "genome", mg_root)
    gen_vcf = _make_file(entry.folder / "ivan_VarQC.vcf.gz", b"gen-vcf")
    lab_bam = _make_file(entry.folder / "ivan.bam", b"lab-bam")
    add_files(entry, [catalog_file(gen_vcf, mg_root), catalog_file(lab_bam, mg_root)])
    entry.files[0].origin = "generated"
    entry.files[1].origin = "lab"
    entry.save()

    with _serve(tmp_path, [mg_root], browse_roots=[mg_root]) as client:
        inv = _inventory(client, including_unlisted=True)
        [person] = inv["people"]

        # Remove person without deleting files -> files move to unassigned but retain TOML overlay.
        status, removed_rev = client.request(
            "POST",
            f"/library/people/{person['id']}/remove",
            {"version": inv["version"], "confirmed": True},
        )
        assert status == 200
        after_remove = _inventory(client, including_unlisted=True)
        assert after_remove["people"] == []
        unassigned = {item["name"]: item for item in after_remove["unassigned"]}
        assert unassigned["ivan_VarQC.vcf.gz"]["origin"] == "generated"
        assert unassigned["ivan.bam"]["origin"] == "lab"

        # Toggling origin on unassigned files from removed MyGenomes person must sync TOML
        # so effective_origin() reflects the change immediately.
        status, rev = client.request(
            "POST",
            "/library/files/origin",
            {
                "version": removed_rev["version"],
                "file_ids": [unassigned["ivan_VarQC.vcf.gz"]["id"]],
                "origin": "lab",
            },
        )
        assert status == 200
        after_lab = _inventory(client, including_unlisted=True)
        assert after_lab["version"] == rev["version"]
        cur = {item["name"]: item for item in after_lab["unassigned"]}
        assert cur["ivan_VarQC.vcf.gz"]["origin"] == "lab"
        reloaded = load_entry(entry.folder, entry.id)
        vcf_rec = reloaded.find(gen_vcf)
        assert vcf_rec is not None and vcf_rec.origin == "lab"

        # And toggling lab -> generated on the other unassigned file also syncs TOML.
        status, rev2 = client.request(
            "POST",
            "/library/files/origin",
            {
                "version": rev["version"],
                "file_ids": [cur["ivan.bam"]["id"]],
                "origin": "generated",
            },
        )
        assert status == 200
        after_gen = _inventory(client, including_unlisted=True)
        assert after_gen["version"] == rev2["version"]
        cur2 = {item["name"]: item for item in after_gen["unassigned"]}
        assert cur2["ivan.bam"]["origin"] == "generated"
        bam_rec = load_entry(entry.folder, entry.id).find(lab_bam)
        assert bam_rec is not None and bam_rec.origin == "generated"


def test_2199_catalog_save_failure_errors_and_never_acks_unapplied_lab_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))

    entry = create_entry("Jules", "genome", mg_root)
    lab_bam = _make_file(entry.folder / "jules.bam", b"lab-bam")
    gen_vcf = _make_file(entry.folder / "jules_VarQC.vcf.gz", b"gen-vcf")
    add_files(entry, [catalog_file(lab_bam, mg_root), catalog_file(gen_vcf, mg_root)])
    entry.files[0].origin = "lab"
    entry.files[1].origin = "generated"
    entry.save()

    reg_path = tmp_path / "state" / "library.json"

    with _serve(
        tmp_path, [mg_root], browse_roots=[mg_root], allow_destructive=True
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        [person] = inv["people"]
        files = _by_name(person)
        reg_before = reg_path.read_text(encoding="utf-8") if reg_path.exists() else None

        # 1. Simulated disk-full (ENOSPC) on catalog save: every metadata edit must fail
        #    with 500 catalog_save_failed (never 200) and leave library.json untouched.
        real_replace = os.replace

        def _enospc_replace(src: Any, dst: Any, **kwargs: Any) -> None:
            if Path(dst).name == GENOME_CONFIG_NAME:
                raise OSError(errno.ENOSPC, "No space left on device")
            real_replace(src, dst, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(os, "replace", _enospc_replace)

            status, err = client.request(
                "POST",
                "/library/files/origin",
                {
                    "version": inv["version"],
                    "file_ids": [files["jules_VarQC.vcf.gz"]["id"]],
                    "origin": "lab",
                },
            )
            assert (status, err["error"]["code"]) == (500, "catalog_save_failed")

            status, err = client.request(
                "POST",
                f"/library/people/{person['id']}",
                {
                    "version": inv["version"],
                    "name": "Jules Updated",
                    "note": "",
                    "first_tested": "2024",
                },
            )
            assert (status, err["error"]["code"]) == (500, "catalog_save_failed")

            status, err = client.request(
                "POST",
                f"/library/people/{person['id']}/primary",
                {
                    "version": inv["version"],
                    "file_id": files["jules_VarQC.vcf.gz"]["id"],
                },
            )
            assert (status, err["error"]["code"]) == (500, "catalog_save_failed")

            status, err = client.request(
                "POST",
                f"/library/files/{files['jules.bam']['id']}/visibility",
                {"version": inv["version"], "confirmed": True, "listed": False},
            )
            assert (status, err["error"]["code"]) == (500, "catalog_save_failed")

        reg_after = reg_path.read_text(encoding="utf-8") if reg_path.exists() else None
        assert reg_after == reg_before
        assert list(entry.folder.glob(f".{GENOME_CONFIG_NAME}.*.tmp")) == []

        # 2. Real read-only folder on non-root POSIX also fails closed (never returns 200).
        if sys.platform != "win32" and os.geteuid() != 0:
            entry.folder.chmod(0o555)
            try:
                status, err = client.request(
                    "POST",
                    "/library/files/origin",
                    {
                        "version": inv["version"],
                        "file_ids": [files["jules_VarQC.vcf.gz"]["id"]],
                        "origin": "lab",
                    },
                )
                assert (status, err["error"]["code"]) == (500, "catalog_save_failed")
            finally:
                entry.folder.chmod(0o755)

        # 3. Once writable again, marking jules_VarQC.vcf.gz as lab succeeds and protects it from deletion.
        status, rev = client.request(
            "POST",
            "/library/files/origin",
            {
                "version": inv["version"],
                "file_ids": [files["jules_VarQC.vcf.gz"]["id"]],
                "origin": "lab",
            },
        )
        assert status == 200
        after_lab = _inventory(client, including_unlisted=True)
        assert after_lab["version"] == rev["version"]
        assert _by_name(after_lab["people"][0])["jules_VarQC.vcf.gz"]["origin"] == "lab"
        status, preview = client.request(
            "GET", f"/library/people/{person['id']}/removable-outputs"
        )
        assert status == 200
        assert preview["files"] == []
        reg_json = json.loads(reg_path.read_text(encoding="utf-8"))
        assert files["jules_VarQC.vcf.gz"]["id"] not in reg_json.get("origins", {})

        # 4. After removing person without deleting files, catalog save failure on an
        #    unassigned file from that removed person also returns 500 (never 200).
        status, removed_rev = client.request(
            "POST",
            f"/library/people/{person['id']}/remove",
            {"version": rev["version"], "confirmed": True},
        )
        assert status == 200
        with monkeypatch.context() as mp:
            mp.setattr(os, "replace", _enospc_replace)
            status, err = client.request(
                "POST",
                "/library/files/origin",
                {
                    "version": removed_rev["version"],
                    "file_ids": [files["jules_VarQC.vcf.gz"]["id"]],
                    "origin": "generated",
                },
            )
            assert (status, err["error"]["code"]) == (500, "catalog_save_failed")


def test_2255_sidecar_owner_lookup_reused_once_per_directory_in_plan_and_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "genomes"
    folder = root / "Grace" / "wgse"
    unscanned_lab_vcf = _make_file(folder / "s00.vcf", b"unscanned-lab-vcf")
    shared_csi = _make_file(folder / "s00.vcf.csi", b"shared-csi")

    files: list[LibraryFile] = []
    locations: dict[str, Path] = {}
    stamps: dict[str, tuple[int, ...]] = {}
    for idx in range(12):
        vcf_gz = _make_file(folder / f"s{idx:02d}.vcf.gz", f"gen-{idx}".encode())
        _make_file(folder / f"s{idx:02d}.vcf.gz.tbi", f"tbi-{idx}".encode())
        if idx > 0:
            _make_file(folder / f"s{idx:02d}.vcf.csi", f"csi-{idx}".encode())
        fid = _id(vcf_gz)
        files.append(
            LibraryFile(
                id=fid,
                name=vcf_gz.name,
                kind="VCF",
                size_bytes=vcf_gz.stat().st_size,
                status="ready",
                origin="generated",
            )
        )
        locations[fid] = vcf_gz
        stamps[fid] = file_stamp(vcf_gz.lstat())

    guard = PathGuard([root], allow_destructive=True)
    real_listdir = os.listdir
    listdir_calls = 0

    def _counting_listdir(path: Any = ".") -> list[str]:
        nonlocal listdir_calls
        listdir_calls += 1
        return real_listdir(path)

    monkeypatch.setattr(os, "listdir", _counting_listdir)

    items, sidecar_stamps = removable_outputs_plan(files, locations, guard)
    assert listdir_calls == 1
    by_name = {item["name"]: item for item in items}
    assert [Path(p).name for p in by_name["s00.vcf.gz"]["indexes"]] == [
        "s00.vcf.gz.tbi"
    ]
    assert sorted(Path(p).name for p in by_name["s01.vcf.gz"]["indexes"]) == [
        "s01.vcf.csi",
        "s01.vcf.gz.tbi",
    ]

    listdir_calls = 0
    deleted = delete_verified_outputs(
        [item["id"] for item in files],
        {item["id"]: item for item in files},
        locations,
        stamps,
        guard,
        expected_sidecars=sidecar_stamps,
    )
    assert listdir_calls == 1
    assert unscanned_lab_vcf.exists()
    assert shared_csi.exists()
    assert len(deleted) == 12 + 12 + 11  # 12 vcf.gz + 12 .tbi + 11 unshared .csi


def test_2654_unlink_verified_file_deletes_directly_without_staging_dir(
    tmp_path: Path,
) -> None:
    root = tmp_path / "genomes"
    output = _make_file(root / "Ann" / "wgse" / "calls.vcf.gz", b"generated")
    guard = PathGuard([root], allow_destructive=True)
    verified = verify_regular_file_in_root(output, guard)

    unlink_verified_file(verified, guard, expected_stamp=file_stamp(verified.info))

    assert not output.exists()
    assert list(output.parent.iterdir()) == []


def test_2654_unlink_verified_file_refuses_swapped_or_missing_file_as_library_changed(
    tmp_path: Path,
) -> None:
    root = tmp_path / "genomes"
    output = _make_file(root / "Ann" / "wgse" / "calls.vcf.gz", b"generated")
    guard = PathGuard([root], allow_destructive=True)
    verified = verify_regular_file_in_root(output, guard)
    expected = file_stamp(verified.info)

    staged = output.with_name(output.name + ".swap")
    staged.write_bytes(b"replacement-file")
    os.replace(staged, output)

    with pytest.raises(RequestError) as swapped_err:
        unlink_verified_file(verified, guard, expected_stamp=expected)
    assert (swapped_err.value.status, swapped_err.value.code) == (
        409,
        "library_changed",
    )
    assert output.read_bytes() == b"replacement-file"

    output.unlink()
    with pytest.raises(RequestError) as missing_err:
        unlink_verified_file(verified, guard, expected_stamp=expected)
    assert (missing_err.value.status, missing_err.value.code) == (
        409,
        "library_changed",
    )


def test_2654_unlink_verified_file_maps_os_permission_error_to_delete_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "genomes"
    output = _make_file(root / "Ann" / "wgse" / "calls.vcf.gz", b"generated")
    guard = PathGuard([root], allow_destructive=True)
    verified = verify_regular_file_in_root(output, guard)

    def _deny_unlink(*args: Any, **kwargs: Any) -> None:
        raise PermissionError(errno.EACCES, "denied")

    if sys.platform == "win32":
        monkeypatch.setattr(Path, "unlink", _deny_unlink)
    else:
        monkeypatch.setattr(os, "unlink", _deny_unlink)

    with pytest.raises(RequestError) as err:
        unlink_verified_file(verified, guard, expected_stamp=file_stamp(verified.info))
    assert (err.value.status, err.value.code) == (500, "delete_failed")
    assert output.read_bytes() == b"generated"


def test_2654_swapped_output_keeps_both_output_and_sidecar(tmp_path: Path) -> None:
    root = tmp_path / "genomes"
    output = _make_file(root / "Ann" / "wgse" / "calls.vcf.gz", b"generated")
    index = _make_file(root / "Ann" / "wgse" / "calls.vcf.gz.tbi", b"index")
    guard = PathGuard([root], allow_destructive=True)
    file_id = _id(output)
    file = LibraryFile(
        id=file_id,
        name=output.name,
        kind="VCF",
        size_bytes=output.stat().st_size,
        status="ready",
        origin="generated",
    )
    stamps = {file_id: file_stamp(output.lstat())}

    staged = output.with_name(output.name + ".swap")
    staged.write_bytes(b"replacement-output")
    os.replace(staged, output)

    with pytest.raises(RequestError) as err:
        delete_verified_outputs(
            [file_id], {file_id: file}, {file_id: output}, stamps, guard
        )
    assert (err.value.status, err.value.code) == (409, "library_changed")
    assert output.read_bytes() == b"replacement-output"
    assert index.read_bytes() == b"index"


def test_2654_unlink_verified_file_recovers_legacy_quarantine_slot(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "genomes"
    folder = root / "Ann" / "wgse"
    output = _make_file(folder / "calls.vcf.gz", b"generated")
    quarantine = folder / ".wgse-delete-quarantine"
    stranded_slot = quarantine / "slot-legacy-1"
    stranded = _make_file(stranded_slot / "lab_original.bam", b"lab-bytes")
    _make_file(quarantine / "slot-legacy-1.lock", b"")

    guard = PathGuard([root], allow_destructive=True)
    verified = verify_regular_file_in_root(output, guard)

    with caplog.at_level(logging.WARNING):
        unlink_verified_file(verified, guard, expected_stamp=file_stamp(verified.info))

    assert not output.exists()
    assert not stranded.exists()
    assert not quarantine.exists()
    assert (folder / "lab_original.bam").read_bytes() == b"lab-bytes"
    assert any("Restored" in record.getMessage() for record in caplog.records)


def test_2654_legacy_quarantine_recovery_never_overwrites_existing_file(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "genomes"
    folder = root / "Ann" / "wgse"
    output = _make_file(folder / "calls.vcf.gz", b"generated")
    newer = _make_file(folder / "lab_original.bam", b"newer-bytes")
    quarantine = folder / ".wgse-delete-quarantine"
    stranded = _make_file(quarantine / "slot-legacy-2" / "lab_original.bam", b"old")
    lock_file = _make_file(quarantine / "slot-legacy-2.lock", b"")

    guard = PathGuard([root], allow_destructive=True)
    verified = verify_regular_file_in_root(output, guard)

    with caplog.at_level(logging.WARNING):
        unlink_verified_file(verified, guard, expected_stamp=file_stamp(verified.info))

    assert not output.exists()
    assert newer.read_bytes() == b"newer-bytes"
    assert stranded.read_bytes() == b"old"
    assert lock_file.exists()
    assert any(
        "Could not restore legacy quarantined file" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Hard-link fallback refusal applies to POSIX os.link restoration",
)
def test_2654_legacy_quarantine_recovery_leaves_file_when_hard_link_unsupported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    root = tmp_path / "genomes"
    folder = root / "Ann" / "wgse"
    output = _make_file(folder / "calls.vcf.gz", b"generated")
    quarantine = folder / ".wgse-delete-quarantine"
    stranded = _make_file(
        quarantine / "slot-legacy-exfat" / "lab_original.bam", b"stranded-bytes"
    )
    lock_file = _make_file(quarantine / "slot-legacy-exfat.lock", b"")

    def _refuse_hard_link(*args: Any, **kwargs: Any) -> None:
        raise OSError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "link", _refuse_hard_link)

    guard = PathGuard([root], allow_destructive=True)
    verified = verify_regular_file_in_root(output, guard)

    with caplog.at_level(logging.WARNING):
        unlink_verified_file(verified, guard, expected_stamp=file_stamp(verified.info))

    assert not output.exists()
    assert not (folder / "lab_original.bam").exists()
    assert stranded.read_bytes() == b"stranded-bytes"
    assert lock_file.exists()
    assert any(
        "Could not restore legacy quarantined file" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX symlink creation does not require elevation"
)
def test_2654_legacy_quarantine_recovery_never_follows_symlinked_slot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    root = tmp_path / "genomes"
    folder = root / "Ann" / "wgse"
    outside = tmp_path / "outside"
    secret = _make_file(outside / "secret.bam", b"outside-secret")
    output = _make_file(folder / "calls.vcf.gz", b"generated")
    quarantine = folder / ".wgse-delete-quarantine"
    quarantine.mkdir(parents=True)

    # 1. Static symlinked slot pointing outside the allowed root.
    static_slot = quarantine / "slot-static-link"
    os.symlink(outside, static_slot)
    static_lock = _make_file(quarantine / "slot-static-link.lock", b"")

    # 2. Real slot swapped to a symlink after its lock is acquired (TOCTOU).
    swap_slot = quarantine / "slot-swap-link"
    swap_slot.mkdir()
    swap_lock = _make_file(quarantine / "slot-swap-link.lock", b"")
    real_try_lock = try_local_lock

    @contextlib.contextmanager
    def _swap_after_lock(
        path: str | Path, *, dir_fd: int | None = None
    ) -> Iterator[bool]:
        with real_try_lock(path, dir_fd=dir_fd) as held:
            if (
                held
                and str(path).endswith("slot-swap-link.lock")
                and swap_slot.is_dir()
            ):
                swap_slot.rmdir()
                os.symlink(outside, swap_slot)
            yield held

    monkeypatch.setattr(library_outputs, "try_local_lock", _swap_after_lock)

    guard = PathGuard([root], allow_destructive=True)
    verified = verify_regular_file_in_root(output, guard)

    with caplog.at_level(logging.WARNING):
        unlink_verified_file(verified, guard, expected_stamp=file_stamp(verified.info))

    assert not output.exists()
    assert secret.read_bytes() == b"outside-secret"
    assert not (folder / "secret.bam").exists()
    assert static_slot.is_symlink() and static_lock.exists()
    assert swap_slot.is_symlink() and swap_lock.exists()
    assert any(
        "Skipping legacy quarantine slot" in record.getMessage()
        for record in caplog.records
    )


def test_2654_legacy_quarantine_recovery_skips_busy_and_unverifiable_slots(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "genomes"
    folder = root / "Ann" / "wgse"
    output1 = _make_file(folder / "calls1.vcf.gz", b"generated-1")
    output2 = _make_file(folder / "calls2.vcf.gz", b"generated-2")
    quarantine = folder / ".wgse-delete-quarantine"

    busy_file = _make_file(quarantine / "slot-busy" / "in_flight.bam", b"busy-bytes")
    busy_lock = _make_file(quarantine / "slot-busy.lock", b"")
    nolock_file = _make_file(
        quarantine / "slot-no-lock" / "unverifiable.bam", b"unverifiable-bytes"
    )
    free_file = _make_file(quarantine / "slot-free" / "recovered.bam", b"free-bytes")
    free_lock = _make_file(quarantine / "slot-free.lock", b"")

    guard = PathGuard([root], allow_destructive=True)
    verified1 = verify_regular_file_in_root(output1, guard)

    with caplog.at_level(logging.WARNING), try_local_lock(busy_lock) as held:
        assert held
        unlink_verified_file(
            verified1, guard, expected_stamp=file_stamp(verified1.info)
        )

    assert not output1.exists()
    # Unlocked legacy slot was restored and cleaned up.
    assert (folder / "recovered.bam").read_bytes() == b"free-bytes"
    assert not free_file.exists()
    assert not (quarantine / "slot-free").exists()
    assert not free_lock.exists()
    # Busy and lockless slots were skipped untouched.
    assert busy_file.read_bytes() == b"busy-bytes"
    assert busy_lock.exists()
    assert not (folder / "in_flight.bam").exists()
    assert nolock_file.read_bytes() == b"unverifiable-bytes"
    assert not (folder / "unverifiable.bam").exists()
    assert any(
        "Skipping busy legacy quarantine slot" in record.getMessage()
        for record in caplog.records
    )
    assert any(
        "lock slot-no-lock.lock is missing" in record.getMessage()
        for record in caplog.records
    )

    # Once the busy lock is released, a later deletion recovers that slot cleanly.
    verified2 = verify_regular_file_in_root(output2, guard)
    unlink_verified_file(verified2, guard, expected_stamp=file_stamp(verified2.info))
    assert not output2.exists()
    assert (folder / "in_flight.bam").read_bytes() == b"busy-bytes"
    assert not busy_file.exists()
    assert not (quarantine / "slot-busy").exists()
    assert not busy_lock.exists()
    # Lockless slot still remains untouched.
    assert nolock_file.read_bytes() == b"unverifiable-bytes"

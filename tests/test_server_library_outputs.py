"""HTTP and low-level tests for #2199: symlink-safe confirmed deletion of generated outputs."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.server_helpers import _serve
from tests.test_server_library import _inventory
from wgsextract_cli.server.library_outputs import (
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

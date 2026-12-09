"""Regression tests for #2255: incomplete or unreadable My Genomes catalog
discovery blocks destructive output deletion, on the library.json and the
shared catalog paths."""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from tests.server_helpers import _serve
from tests.test_server_library import _inventory
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.genome_library import GENOME_CONFIG_NAME
from wgsextract_cli.core.mygenomes.catalog import create_entry
from wgsextract_cli.core.mygenomes.plan import add_files, catalog_file


def _make_file(path: Path, data: bytes = b"synthetic") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _by_name(person: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["name"]: item for item in person["files"]}


def _people_by_name(inv: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {person["name"]: person for person in inv["people"]}


def test_2255_unreadable_malformed_symlinked_or_oversized_catalog_blocks_destructive_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared_catalog: bool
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
                mygenomes_root=mg_root if shared_catalog else None,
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
        own_dir / "state",
        [own_mg],
        browse_roots=[own_mg],
        allow_destructive=True,
        mygenomes_root=own_mg if shared_catalog else None,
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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared_catalog: bool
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
        tmp_path / "state",
        [mg_root],
        browse_roots=[mg_root],
        allow_destructive=True,
        mygenomes_root=mg_root if shared_catalog else None,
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


def test_2255_incomplete_provenance_discovery_caps_block_destructive_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared_catalog: bool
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
        mygenomes_root=mg_root if shared_catalog else None,
    ) as client:
        inv = _inventory(client, including_unlisted=True)
        # The shared catalogs read Z_Omitted without the discovery cap and
        # list the file under it; the cap still marks discovery incomplete.
        shared_person = _people_by_name(inv)[
            "Z_Omitted" if shared_catalog else "Shared"
        ]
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
        mygenomes_root=mg_deep if shared_catalog else None,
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

"""macOS dataless files must not be opened by library scans or imports."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.server_helpers import _serve
from tests.test_online_only_files import _forbid_reads
from tests.test_shared_library_mygenomes import _inventory, _vcf
from wgsextract_cli.api._specs.mygenomes import MyGenomesImportParams
from wgsextract_cli.commands.mygenomes import run_import
from wgsextract_cli.core import paths
from wgsextract_cli.core.mygenomes.catalog import create_entry
from wgsextract_cli.core.mygenomes.plan import add_files, catalog_file
from wgsextract_cli.core.mygenomes.scan import PLAN_SCHEMA
from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.server import library_mygenomes
from wgsextract_cli.server.library import _id
from wgsextract_cli.server.operations import PathGuard

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Simulates macOS on POSIX")

_SF_DATALESS = 0x40000000
_UF_COMPRESSED = 0x00000020


def _patch_macos_stat_flags(
    monkeypatch: pytest.MonkeyPatch, flags_by_path: dict[Path, int]
) -> None:
    flags_by_inode = {
        path.stat().st_ino: flags for path, flags in flags_by_path.items()
    }
    real_stat = os.stat

    def stat_with_flags(*args: Any, **kwargs: Any) -> Any:
        info = real_stat(*args, **kwargs)
        if info.st_ino not in flags_by_inode:
            return info
        fields = {
            name: getattr(info, name) for name in dir(info) if name.startswith("st_")
        }
        fields["st_flags"] = flags_by_inode[info.st_ino]
        return SimpleNamespace(**fields)

    macos = SimpleNamespace(platform="darwin")
    monkeypatch.setattr(paths, "sys", macos)
    monkeypatch.setattr(library_mygenomes, "sys", macos)
    monkeypatch.setattr(os, "stat", stat_with_flags)


def test_is_cloud_offline_path_checks_macos_dataless_not_compression(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sample = tmp_path / "sample.vcf"
    sample.touch()
    compressed = tmp_path / "compressed.vcf"
    compressed.touch()
    folder = tmp_path / "folder"
    folder.mkdir()
    link = tmp_path / "link.vcf"
    link.symlink_to(sample)
    _patch_macos_stat_flags(
        monkeypatch,
        {sample: _SF_DATALESS, compressed: _UF_COMPRESSED, folder: _SF_DATALESS},
    )
    attempts = _forbid_reads(monkeypatch, {sample, compressed})

    assert paths.is_cloud_offline_path(sample, follow_symlinks=False)
    assert not paths.is_cloud_offline_path(compressed)
    assert not paths.is_cloud_offline_path(folder)
    assert paths.is_cloud_offline_path(link)
    assert not paths.is_cloud_offline_path(link, follow_symlinks=False)
    monkeypatch.setattr(paths, "sys", SimpleNamespace(platform="linux"))
    assert not paths.is_cloud_offline(sample.stat())
    assert not paths.is_cloud_offline_path(sample)
    assert attempts == []


def test_library_scan_with_origin_marks_and_import_do_not_open_macos_placeholder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    managed = tmp_path / "managed"
    managed.mkdir()
    intake = tmp_path / "intake"
    sample = _vcf(intake / "Alice" / "LAB1234.vcf", "LAB1234")
    state = tmp_path / "state"
    state.mkdir()
    # A mark on a different path exercises the fallback canonical lookup for sample.
    (state / "library.json").write_text(
        json.dumps(
            {
                "revision": "test",
                "assignments": {},
                "people": {},
                "visibility": {},
                "origins": {_id(intake / "a-different.vcf"): "generated"},
            }
        ),
        encoding="utf-8",
    )
    _patch_macos_stat_flags(monkeypatch, {sample: _SF_DATALESS})
    attempts = _forbid_reads(monkeypatch, {sample})

    with _serve(
        tmp_path, [managed], browse_roots=[intake], mygenomes_root=managed
    ) as client:
        status, plan = client.request("POST", "/library/scan", {"path": str(intake)})
        assert status == 200, plan
        [proposal] = plan["entries"]
        [file] = proposal["files"]
        assert file["name"] == sample.name
        assert file["include"] is False

        version = _inventory(client)["version"]
        status, skipped = client.request(
            "POST", "/library/import", {"version": version, "plan": plan}
        )
        assert status == 200, skipped
        assert skipped["imported"] == []

        file["include"] = True
        status, refused = client.request(
            "POST", "/library/import", {"version": version, "plan": plan}
        )
        assert (status, refused["error"]["code"]) == (409, "online_only")
        assert _inventory(client)["people"] == []

    assert attempts == []


def test_load_mygenomes_catalog_keeps_macos_placeholder_without_opening_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    managed = tmp_path / "managed"
    sample = _vcf(tmp_path / "intake" / "sample.vcf", "LAB1234")
    entry = create_entry("Alice", "genome", managed)
    add_files(entry, [catalog_file(sample, managed)])
    entry.save()
    _patch_macos_stat_flags(monkeypatch, {sample: _SF_DATALESS})
    attempts = _forbid_reads(monkeypatch, {sample})

    snapshot = library_mygenomes.load_mygenomes_catalog(managed, PathGuard([managed]))

    [(file, _)] = snapshot.files.values()
    assert file["name"] == sample.name
    assert file["status"] == "online_only"
    assert attempts == []


@pytest.mark.parametrize("offline_file", ["plan.json", "sample.vcf"])
def test_mygenomes_import_refuses_macos_placeholder_before_opening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, offline_file: str
) -> None:
    managed = tmp_path / "managed"
    sample = _vcf(tmp_path / "sample.vcf", "LAB1234")
    plan = tmp_path / "plan.json"
    plan.write_text(
        json.dumps(
            {"schema": PLAN_SCHEMA, "entries": [{"files": [{"path": str(sample)}]}]}
        ),
        encoding="utf-8",
    )
    placeholder = tmp_path / offline_file
    _patch_macos_stat_flags(monkeypatch, {placeholder: _SF_DATALESS})
    attempts = _forbid_reads(monkeypatch, {placeholder})

    with pytest.raises(UsageError, match=paths.online_only_message(placeholder)):
        run_import(MyGenomesImportParams(plan=plan, mygenomes_library=managed))

    assert not managed.exists()
    assert attempts == []

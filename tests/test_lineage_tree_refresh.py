import argparse
import zipfile
from pathlib import Path

import pytest

from scripts import check_lineage_trees as check
from scripts.refresh_lineage_trees import file_pin, stage_mt


def test_offline_lists_pins_without_fetching(monkeypatch, capsys):
    def upstream(tree):
        pytest.fail(f"Offline check fetched {tree}")

    monkeypatch.setattr(check, "upstream", upstream)
    assert check.check(online=False) == 0
    result = capsys.readouterr().out
    assert "Offline:" in result
    assert "yfull:" in result
    assert "mitotree-rcrs:" in result


def test_online_compares_numeric_versions_and_reports_failed_checks(
    monkeypatch, capsys
):
    def upstream(tree):
        if tree == "yfull":
            return "14.10.00", "https://example.org/tree", None
        if tree == "mitotree-rcrs":
            raise OSError("network unavailable")
        pin = check.read_pins(check.MT_PINS)["trees"][tree]
        return pin["version"], pin["url"], pin["sha256"]

    monkeypatch.setattr(check, "upstream", upstream)
    assert check.check(online=True) == 1
    result = capsys.readouterr().out
    assert "14.10.00 (update available)" in result
    assert "check failed: network unavailable" in result
    assert "phylotree-rcrs:" in result


def make_zip(path: Path, tree: str, *, extra: str | None = None) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("tree.xml", f"<phylotree>{tree}</phylotree>")
        archive.writestr("tree.yaml", "tree: tree.xml")
        archive.writestr("weights.txt", "42G\t1")
        if extra:
            archive.writestr(extra, "")


def test_mt_stage_keeps_original_zip_and_detects_changed_branch(tmp_path):
    old, new = tmp_path / "old.zip", tmp_path / "new.zip"
    make_zip(
        old, '<haplogroup name="A"><details><poly>42G</poly></details></haplogroup>'
    )
    make_zip(
        new,
        '<haplogroup name="A"><details><poly>42T</poly></details>'
        '<haplogroup name="A1"/></haplogroup>',
    )
    pin = {"version": "2026.05.06", "license": "CC-BY-NC-ND-4.0", **file_pin(old)}
    args = argparse.Namespace(
        previous=old,
        archive=new,
        tree="mitotree-rcrs",
        version="2026.12.01",
        sha256=file_pin(new)["sha256"],
    )
    out = tmp_path / "stage"
    out.mkdir()
    result = stage_mt(args, out, pin)
    assert (out / "mitotree-rcrs-2026.12.01.zip").read_bytes() == new.read_bytes()
    assert result["entry"]["license"] == pin["license"]
    assert result["entry"]["url"].startswith("https://github.com/genebygene/mitotree/")
    assert result["changes"]["added"]["examples"] == ["A1"]
    assert result["changes"]["changed"]["examples"] == ["A"]


@pytest.mark.parametrize("damage", ["unexpected member", "changed pinned bytes"])
def test_mt_stage_rejects_unexpected_archive(tmp_path, damage):
    old, new = tmp_path / "old.zip", tmp_path / "new.zip"
    tree = '<haplogroup name="A"/>'
    make_zip(old, tree)
    make_zip(
        new,
        tree + '<haplogroup name="B"/>',
        extra="../weights.txt" if damage == "unexpected member" else None,
    )
    pin = {"version": "1.0", **file_pin(old)}
    version = "1.1" if damage == "unexpected member" else "1.0"
    args = argparse.Namespace(
        previous=old,
        archive=new,
        tree="phylotree-fu-rcrs",
        version=version,
        sha256=file_pin(new)["sha256"],
    )
    with pytest.raises(ValueError, match="ZIP member|SHA-256"):
        stage_mt(args, tmp_path, pin)

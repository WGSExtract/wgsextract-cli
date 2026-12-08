"""The My Genomes scan's folder walk (#2309): quick and deep limits, links
never followed, online-only files never opened, cancel, and the reference
folders and DNA-test header templates a scan never proposes. The CLI scan
uses the same walk with the deep limits."""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from tests.test_mygenomes import _cli, _raw, _vcf
from tests.test_online_only_files import (
    _CLOUD_REPARSE_TAG,
    _forbid_reads,
    _patch_cloud_stats,
)
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.mygenomes.scan import scan
from wgsextract_cli.core.mygenomes.walk import (
    DEEP_LIMITS,
    QUICK_LIMITS,
    FolderWalk,
    ScanCancelled,
    ScanLimits,
)
from wgsextract_cli.core.paths import FILE_ATTRIBUTE_OFFLINE
from wgsextract_cli.core.pinned_folder import PinnedFolder

_symlinks = pytest.mark.skipif(
    sys.platform == "win32", reason="symbolic links need privileges on Windows"
)


def _fastq(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("@r1\nACGT\n+\nIIII\n", encoding="utf-8")
    return path


def _names(plan: dict[str, Any]) -> set[str]:
    return {
        Path(f["path"]).name
        for item in [*plan["entries"], *plan["singlets"]]
        for f in item["files"]
    }


def _scan(root: Path, library: Path, limits: ScanLimits) -> dict[str, Any]:
    return scan([root], [], library, walk=FolderWalk(limits))


def test_quick_limits_stop_the_walk_and_say_which_limit(tmp_path: Path) -> None:
    library = tmp_path / "library"
    root = tmp_path / "results"
    _fastq(root / "ok" / "a_R1.fastq")
    _fastq(root / "deep" / "l1" / "b_R1.fastq")
    _fastq(root / "deep" / "l1" / "c_R1.fastq")

    assert QUICK_LIMITS == ScanLimits(depth=8, entries=10_000, files=500)
    assert DEEP_LIMITS.entries is None and DEEP_LIMITS.files is None

    whole = _scan(root, library, QUICK_LIMITS)
    assert _names(whole) == {"a_R1.fastq", "b_R1.fastq", "c_R1.fastq"}
    assert "limited" not in whole

    shallow = _scan(root, library, ScanLimits(depth=1, entries=None, files=None))
    assert _names(shallow) == {"a_R1.fastq"}
    assert shallow["limited"] == {"reason": "depth", "limit": 1}

    few_files = _scan(root, library, ScanLimits(depth=None, entries=None, files=2))
    assert len(_names(few_files)) == 2
    assert few_files["limited"] == {"reason": "files", "limit": 2}

    few_entries = _scan(root, library, ScanLimits(depth=None, entries=3, files=None))
    assert few_entries["limited"] == {"reason": "entries", "limit": 3}
    assert "c_R1.fastq" not in _names(few_entries)


def test_a_cancelled_walk_stops_the_scan(tmp_path: Path) -> None:
    root = tmp_path / "results"
    _fastq(root / "a_R1.fastq")
    cancel = threading.Event()
    cancel.set()
    walk = FolderWalk(DEEP_LIMITS, cancel=cancel)
    with pytest.raises(ScanCancelled):
        scan([root], [], tmp_path / "library", walk=walk)
    assert walk.progress() == {"folders": 1, "entries": 0, "files": 0}


@_symlinks
def test_cli_scan_never_follows_links_and_flags_online_only_without_opening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "library"
    outside = tmp_path / "outside"
    secret = _vcf(outside / "SECRET1.vcf", "SECRET1")
    _vcf(outside / "nested" / "SECRET2.vcf", "SECRET2")
    root = tmp_path / "results"
    local = _vcf(root / "Alice" / "AL123.vcf", "AL123")
    cloud = _vcf(root / "Alice" / "AL123_calls.vcf", "AL123")
    os.symlink(secret, root / "Alice" / "AL123_link.vcf")
    os.symlink(outside / "nested", root / "Alice" / "linked_dir")

    _patch_cloud_stats(
        monkeypatch, {cloud.stat().st_ino: (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)}
    )
    attempts = _forbid_reads(monkeypatch, {cloud})

    code, result = _cli(
        "--json", "mygenomes", "scan", str(root), "--mygenomes-library", str(library)
    )
    assert code == 0, result
    plan = result["details"]
    assert attempts == []
    assert "limited" not in plan
    assert "SECRET" not in str(plan)
    files = {Path(f["path"]).name: f for e in plan["entries"] for f in e["files"]}
    assert set(files) == {local.name, cloud.name}
    assert files[cloud.name]["online_only"] is True
    assert "stats" not in files[cloud.name]
    assert "online_only" not in files[local.name]
    assert files[local.name]["stats"]["build"] == "hg38"


@_symlinks
def test_a_link_swapped_in_after_listing_is_not_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = _vcf(tmp_path / "outside" / "secret.vcf", "SECRET_OUTSIDE")
    root = tmp_path / "results"
    swapped = _vcf(root / "AL123.vcf", "AL123")
    real_open = PinnedFolder.open

    def swap_then_open(
        self: PinnedFolder, name: str, flags: int, mode: int = 0o666
    ) -> int:
        if name == swapped.name and not swapped.is_symlink():
            swapped.unlink()
            os.symlink(outside, swapped)
        return real_open(self, name, flags, mode)

    monkeypatch.setattr(PinnedFolder, "open", swap_then_open)
    plan = scan([root], [], tmp_path / "library")
    assert swapped.is_symlink()
    assert "SECRET_OUTSIDE" not in str(plan)
    [entry] = plan["entries"]
    assert [f.get("stats") for f in entry["files"]] == [None]


def test_scans_never_propose_reference_folders_or_header_templates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "library"
    root = tmp_path / "intake"
    _vcf(root / "Alice" / "AL123.vcf", "AL123")
    configured = root / "custom_ref_root"
    _vcf(configured / "hg38_sites.vcf", "REF1")
    _vcf(configured / "nested" / "dbsnp.vcf", "REF2")
    _raw(root / "raw_file_templates" / "23andme_v5_full.txt")
    _vcf(root / "raw_file_templates" / "sub" / "template.vcf", "TPL")
    (root / "reflib" / "downloads").mkdir(parents=True)
    _vcf(root / "reflib" / "genomes" / "grch38_sites.vcf", "REFLIB")
    template = root / "Carol" / "head" / "23andme_v5.txt"
    template.parent.mkdir(parents=True)
    template.write_text(
        "# This data file generated by 23andMe\n# rsid\tchromosome\tposition\tgenotype\n",
        encoding="utf-8",
    )
    (root / "Carol" / "header").mkdir()
    (root / "Carol" / "header" / "ancestry_v2.txt").write_text(
        "# AncestryDNA raw data download\nrsid\tchromosome\tposition\tallele1\tallele2\n",
        encoding="utf-8",
    )
    real_kit = _raw(root / "Carol" / "head" / "23andme_real.txt")
    monkeypatch.setitem(settings, "reference_library", str(configured.resolve()))

    for layout in ("auto", "single-tester", "subfolders-per-tester"):
        plan = scan([root], [], library, layout=layout)  # type: ignore[arg-type]
        assert _names(plan) == {"AL123.vcf", real_kit.name}, layout

    for start in (
        configured,
        configured / "nested",
        root / "raw_file_templates",
        root / "raw_file_templates" / "sub",
        root / "reflib",
        root / "reflib" / "genomes",
    ):
        assert _names(scan([start], [], library)) == set(), start

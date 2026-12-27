"""The My Genomes scan's folder walk (#2309): quick and deep limits, links
never followed, online-only files never opened, cancel, and the reference
folders and DNA-test header templates a scan never proposes. The CLI scan
uses the same walk with the deep limits."""

from __future__ import annotations

import io
import os
import stat
import sys
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import redirect_stdout, suppress
from pathlib import Path
from typing import Any

import pytest

from tests.online_only_helpers import (
    _CLOUD_REPARSE_TAG,
    _cloud_stat_key,
    _forbid_reads,
    _patch_cloud_stats,
)
from tests.test_mygenomes import _cli, _mg, _raw, _vcf
from wgsextract_cli.core import read_scope
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.mygenomes import scan as scan_module
from wgsextract_cli.core.mygenomes.scan import scan
from wgsextract_cli.core.mygenomes.walk import (
    DEEP_LIMITS,
    QUICK_LIMITS,
    FolderWalk,
    ScanCancelled,
    ScanLimits,
    WalkedFile,
)
from wgsextract_cli.core.paths import FILE_ATTRIBUTE_OFFLINE
from wgsextract_cli.core.pinned_folder import PinnedFolder, StagedPathError
from wgsextract_cli.main import main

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


def _human(*argv: str) -> str:
    """What a command prints without --json."""
    out = io.StringIO()
    with redirect_stdout(out):
        with suppress(SystemExit):
            main(argv)
    return out.getvalue()


def _scan(root: Path, library: Path, limits: ScanLimits) -> dict[str, Any]:
    return scan([root], [], library, walk=FolderWalk(limits))


def test_quick_limits_stop_the_walk_and_say_which_limit(tmp_path: Path) -> None:
    library = tmp_path / "library"
    root = tmp_path / "results"
    _fastq(root / "ok" / "a_R1.fastq")
    _fastq(root / "deep" / "l1" / "b_R1.fastq")
    _fastq(root / "deep" / "l1" / "c_R1.fastq")

    assert QUICK_LIMITS == ScanLimits(depth=8, entries=10_000, files=500)
    assert DEEP_LIMITS == ScanLimits(depth=64, entries=2_000_000, files=None)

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


def test_a_folder_is_listed_no_further_than_the_entry_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "results"
    for index in range(50):
        _fastq(root / f"S{index:02}_R1.fastq")
    listed: list[str] = []
    real_iter_names = PinnedFolder.iter_names

    def counted(self: PinnedFolder) -> Iterator[str]:
        for name in real_iter_names(self):
            listed.append(name)
            yield name

    monkeypatch.setattr(PinnedFolder, "iter_names", counted)
    plan = _scan(root, tmp_path / "library", ScanLimits(None, 5, None))
    assert plan["limited"] == {"reason": "entries", "limit": 5}
    assert len(_names(plan)) == 5
    assert len(listed) == 6


def test_a_cancelled_walk_stops_the_scan(tmp_path: Path) -> None:
    root = tmp_path / "results"
    _fastq(root / "a_R1.fastq")
    cancel = threading.Event()
    cancel.set()
    walk = FolderWalk(DEEP_LIMITS, cancel=cancel)
    with pytest.raises(ScanCancelled):
        scan([root], [], tmp_path / "library", walk=walk)
    assert walk.progress() == {"folders": 1, "entries": 0, "files": 0}


def test_cancel_after_parent_listing_does_not_open_an_empty_subfolder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "results"
    (root / "empty").mkdir(parents=True)
    cancel = threading.Event()
    real_lstat = PinnedFolder.lstat
    real_child = PinnedFolder.child

    def cancel_after_lstat(folder: PinnedFolder, name: str) -> os.stat_result:
        info = real_lstat(folder, name)
        cancel.set()
        return info

    def open_child(
        folder: PinnedFolder, name: str, *, create: bool = False
    ) -> PinnedFolder:
        assert not cancel.is_set(), f"opened {name!r} after cancellation"
        return real_child(folder, name, create=create)

    monkeypatch.setattr(PinnedFolder, "lstat", cancel_after_lstat)
    monkeypatch.setattr(PinnedFolder, "child", open_child)
    walk = FolderWalk(DEEP_LIMITS, cancel=cancel)
    with pytest.raises(ScanCancelled):
        list(walk.walk([root]))
    assert walk.progress() == {"folders": 1, "entries": 1, "files": 0}


class _CancelAfterKeeping(FolderWalk):
    """Cancels once it keeps a file, so the walk ends and grouping begins."""

    def keep(self) -> bool:
        kept = super().keep()
        assert self.cancel is not None
        self.cancel.set()
        return kept


def test_a_cancel_after_the_walk_stops_the_grouping(tmp_path: Path) -> None:
    root = tmp_path / "results"
    _fastq(root / "a_R1.fastq")
    walk = _CancelAfterKeeping(DEEP_LIMITS, cancel=threading.Event())
    with pytest.raises(ScanCancelled):
        scan([root], [], tmp_path / "library", walk=walk)
    assert walk.progress() == {"folders": 1, "entries": 1, "files": 1}


class _ListedWalk(FolderWalk):
    """Lists ``names`` in one folder without touching the disk, as a deep
    scan of a lab folder holding that many files would; FASTQ files are
    never opened. Counts the checks for a cancel once the listing is done,
    and cancels at check ``cancel_at``."""

    def __init__(self, root: Path, names: list[str], cancel_at: int = 0) -> None:
        super().__init__(DEEP_LIMITS, cancel=threading.Event())
        self.root = root
        self.names = names
        self.cancel_at = cancel_at
        self.listed = False
        self.grouping_checks = 0

    def walk(
        self,
        paths: Iterable[Path],
        *,
        skip: Iterable[Path] = (),
        references: tuple[Path, ...] = (),
    ) -> Iterator[WalkedFile]:
        info = os.stat_result((stat.S_IFREG | 0o644, 0, 0, 1, 0, 0, 100, 0, 0, 0))
        folder = PinnedFolder(self.root, None)
        for name in self.names:
            self.entries += 1
            yield WalkedFile(self.root / name, info, folder)
        self.listed = True

    def check_cancel(self) -> None:
        if self.listed:
            self.grouping_checks += 1
            if self.grouping_checks == self.cancel_at:
                assert self.cancel is not None
                self.cancel.set()
        super().check_cancel()


def _one_sample(count: int) -> list[str]:
    return [f"LAB1234_{n:05}_R1.fastq.gz" for n in range(count)]


def test_files_sharing_one_sample_id_group_in_linear_time(tmp_path: Path) -> None:
    """Each of 20,000 files sharing a sample ID joins its test once, not
    once per file sharing it (20,000² joins took minutes)."""
    root = tmp_path / "results"
    root.mkdir()
    walk = _ListedWalk(root, _one_sample(20_000))
    started = time.monotonic()
    plan = scan([root], [], tmp_path / "library", walk=walk)
    assert time.monotonic() - started < 20
    [entry] = plan["entries"]
    assert entry["sample_id"] == "LAB1234"
    assert len(entry["files"]) == 20_000
    # Grouping checks for a cancel at least every 1,000 files
    assert walk.grouping_checks >= 40


def test_a_cancel_while_files_are_grouped_stops_the_grouping(tmp_path: Path) -> None:
    """A cancel that comes while 20,000 files are being joined, 25 checks
    into the grouping, stops it there."""
    root = tmp_path / "results"
    root.mkdir()
    walk = _ListedWalk(root, _one_sample(20_000), cancel_at=25)
    with pytest.raises(ScanCancelled):
        scan([root], [], tmp_path / "library", walk=walk)
    assert walk.grouping_checks == 25


def test_proposal_keys_stay_unique_when_a_name_looks_suffixed() -> None:
    proposals = [
        scan_module.Proposal("genome", name, [], sample_id=name)
        for name in ("a", "a", "a#2", "A", "b")
    ]
    scan_module._keys(proposals)
    assert [p.key for p in proposals] == ["a", "a#2", "a#2#2", "a#3", "b"]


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
        monkeypatch,
        {_cloud_stat_key(cloud.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)},
    )
    attempts = _forbid_reads(monkeypatch, {cloud})

    code, result = _cli(
        "--json", "library", "scan", str(root), "--mygenomes-library", str(library)
    )
    assert code == 0, result
    plan = result["details"]
    assert attempts == []
    assert "limited" not in plan
    assert plan["skipped_links"] == 2
    human = _human("library", "scan", str(root), "--mygenomes-library", str(library))
    assert "Skipped 2 symbolic links" in human
    assert "SECRET" not in str(plan)
    files = {Path(f["path"]).name: f for e in plan["entries"] for f in e["files"]}
    assert set(files) == {local.name, cloud.name}
    assert files[cloud.name]["online_only"] is True
    assert "stats" not in files[cloud.name]
    assert "online_only" not in files[local.name]
    assert files[local.name]["stats"]["build"] == "hg38"


@_symlinks
def test_cli_scan_and_add_follow_a_file_named_through_a_link(tmp_path: Path) -> None:
    library = tmp_path / "library"
    target = _vcf(tmp_path / "drive" / "AL123.vcf", "AL123")
    named = tmp_path / "links" / "alice.vcf"
    named.parent.mkdir()
    os.symlink(target, named)
    _vcf(tmp_path / "links" / "BO456.vcf", "BO456")

    plan = _mg(library, "scan", str(named))
    [entry] = plan["entries"]
    assert [Path(f["path"]) for f in entry["files"]] == [target.resolve()]
    assert entry["files"][0]["stats"]["build"] == "hg38"

    [added] = _mg(library, "add", str(named))["changed"]
    assert added["added"] == [str(target.resolve())]


@_symlinks
def test_cli_scan_and_add_focus_a_real_file_first_found_under_an_alias(
    tmp_path: Path,
) -> None:
    library = tmp_path / "library"
    real = tmp_path / "real"
    selected = _fastq(real / "AL123_R1.fastq")
    _fastq(real / "BO456_R1.fastq")
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)

    [proposal] = _mg(library, "scan", str(alias), str(selected))["entries"]
    assert [Path(f["path"]) for f in proposal["files"]] == [alias / selected.name]

    [added] = _mg(library, "add", str(alias), str(selected))["changed"]
    [path] = added["added"]
    assert Path(path).resolve() == selected.resolve()


@_symlinks
def test_a_folder_that_resolves_outside_the_read_scope_is_refused(
    tmp_path: Path,
) -> None:
    allowed = tmp_path / "allowed"
    _vcf(tmp_path / "outside" / "SECRET1.vcf", "SECRET1")
    allowed.mkdir()
    os.symlink(tmp_path / "outside", allowed / "swapped")
    scope = read_scope.limited_to(lambda p: Path(p).is_relative_to(allowed))
    with scope, pytest.raises(StagedPathError, match="outside the allowed"):
        scan([allowed / "swapped"], [], tmp_path / "library")


@pytest.mark.skipif(sys.platform != "win32", reason="native Windows junctions")
def test_a_junction_in_a_scanned_tree_is_skipped_and_counted(tmp_path: Path) -> None:
    from _winapi import CreateJunction  # type: ignore[attr-defined]

    outside = tmp_path / "outside"
    _vcf(outside / "SECRET1.vcf", "SECRET1")
    root = tmp_path / "results"
    _vcf(root / "AL123.vcf", "AL123")
    CreateJunction(str(outside), str(root / "junction"))

    plan = scan([root], [], tmp_path / "library")
    assert _names(plan) == {"AL123.vcf"}
    assert "SECRET" not in str(plan)
    assert plan["skipped_links"] == 1


@_symlinks
@pytest.mark.parametrize("suffix", ["vcf", "bam", "cram", "txt", "cfa", "zip"])
def test_a_link_swapped_in_after_listing_is_not_proposed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    outside = _vcf(tmp_path / "outside" / "secret.vcf", "SECRET_OUTSIDE")
    root = tmp_path / "results"
    local = _vcf(root / "AL123_calls.vcf", "AL123")
    swapped = root / f"AL123.{suffix}"
    swapped.touch()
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
    assert _names(plan) == {local.name}


@pytest.mark.parametrize("swap", ["symlink", "regular"])
@pytest.mark.parametrize("suffix", ["vcf", "fastq"])
def test_cli_add_refuses_a_file_swapped_after_scanning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, swap: str, suffix: str
) -> None:
    if swap == "symlink" and sys.platform == "win32":
        pytest.skip("symbolic links need privileges on Windows")
    root = tmp_path / "results"
    sample = (
        _vcf(root / "AL123.vcf", "AL123")
        if suffix == "vcf"
        else _fastq(root / "AL123_R1.fastq")
    )
    outside = _vcf(tmp_path / "outside" / "secret.vcf", "SECRET_OUTSIDE")
    library = tmp_path / "library"
    real_scan = scan

    def scan_then_swap(*args: Any, **kwargs: Any) -> dict[str, Any]:
        plan = real_scan(*args, **kwargs)
        assert _names(plan) == {sample.name}
        sample.rename(tmp_path / "original.vcf")
        if swap == "symlink":
            sample.symlink_to(outside)
        else:
            outside.replace(sample)
        return plan

    monkeypatch.setattr("wgsextract_cli.commands.library.manage.scan", scan_then_swap)
    code, result = _cli(
        "--json", "library", "add", str(root), "--mygenomes-library", str(library)
    )
    assert code != 0, result
    assert "the file changed or is unsafe" in str(result)
    assert _mg(library, "list")["entries"] == []


def test_a_recoverable_header_read_failure_keeps_the_verified_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sample = _vcf(tmp_path / "results" / "AL123.vcf", "AL123")

    def unreadable_header(*args: Any, **kwargs: Any) -> Any:
        raise OSError("header read failed")

    monkeypatch.setattr(scan_module, "file_facts_from_stream", unreadable_header)
    plan = scan([sample.parent], [], tmp_path / "library")
    [proposal] = plan["entries"]
    [file] = proposal["files"]
    assert file["name"] == sample.name
    assert "stats" not in file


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


@_symlinks
def test_a_folder_named_through_a_link_into_an_excluded_folder_proposes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "library"
    root = tmp_path / "intake"
    configured = root / "custom_ref_root"
    _vcf(configured / "nested" / "dbsnp.vcf", "REF2")
    _vcf(root / "raw_file_templates" / "sub" / "template.vcf", "TPL")
    (root / "reflib" / "downloads").mkdir(parents=True)
    _vcf(root / "reflib" / "genomes" / "grch38_sites.vcf", "REFLIB")
    monkeypatch.setitem(settings, "reference_library", str(configured.resolve()))
    links = tmp_path / "links"
    links.mkdir()

    for target in (
        configured / "nested",
        root / "raw_file_templates" / "sub",
        root / "reflib" / "genomes",
    ):
        assert _names(scan([target], [], library)) == set(), target
        alias = links / f"chosen-{target.parent.name}"
        os.symlink(target, alias)
        assert _names(scan([alias], [], library)) == set(), alias


@_symlinks
def test_a_folder_named_through_a_link_leaves_out_what_the_real_folder_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = tmp_path / "real"
    _vcf(real / "Alice" / "AL123.vcf", "AL123")
    _vcf(real / "custom_ref" / "sites.vcf", "REF1")
    _vcf(real / "library" / "Bob" / "BO456.vcf", "BO456")
    _vcf(real / "raw_file_templates" / "sub" / "template.vcf", "TPL")
    monkeypatch.setitem(
        settings, "reference_library", str((real / "custom_ref").resolve())
    )
    alias = tmp_path / "alias"
    os.symlink(real, alias)
    library = real / "library"

    for named in (real, alias):
        plan = scan([named], [], library)
        assert _names(plan) == {"AL123.vcf"}, named
        assert "skipped_links" not in plan, named
    [entry] = scan([alias], [], library)["entries"]
    assert [Path(f["path"]) for f in entry["files"]] == [alias / "Alice" / "AL123.vcf"]
    # Scanning the real folder and its alias together lists each file once.
    assert len(scan([real, alias], [], library)["entries"][0]["files"]) == 1

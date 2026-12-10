"""Tests that Windows online-only cloud files are listed and never read by default."""

from __future__ import annotations

import builtins
import gzip
import importlib.util
import io
import json
import os
import stat
import struct
import sys
import zipfile
import zlib
from collections.abc import Callable
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from wgsextract_cli.core import paths as core_paths
from wgsextract_cli.core import read_scope
from wgsextract_cli.core.mygenomes.catalog import create_entry
from wgsextract_cli.core.mygenomes.facts import file_facts, mtdna_fasta_build
from wgsextract_cli.core.mygenomes.files import classify, microarray_vendor
from wgsextract_cli.core.mygenomes.library import entries, entry_files, summary
from wgsextract_cli.core.mygenomes.plan import catalog_file
from wgsextract_cli.core.paths import (
    FILE_ATTRIBUTE_OFFLINE,
    FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
    FILE_ATTRIBUTE_RECALL_ON_OPEN,
    is_cloud_offline,
    is_cloud_offline_path,
    is_reparse_link,
    online_only_message,
)
from wgsextract_cli.core.result_files import fingerprint
from wgsextract_cli.core.sample_workspace import SampleWorkspace
from wgsextract_cli.core.step_identity import file_fingerprint
from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.main import main
from wgsextract_cli.server import library as server_library
from wgsextract_cli.server import library_catalog, library_vcf_copies
from wgsextract_cli.server.library import file_stamp, scan_library
from wgsextract_cli.server.library_browse import browse, opened_genome
from wgsextract_cli.server.library_lineage import (
    AlignmentEvidence,
    AlignmentVerificationCache,
    LibraryIdentity,
)
from wgsextract_cli.server.library_readiness import add_readiness
from wgsextract_cli.server.library_sex import LibrarySexScreen, LibrarySexSnapshot
from wgsextract_cli.server.library_variant_facts import VariantVerdicts
from wgsextract_cli.server.operations import PathGuard, RequestError
from wgsextract_cli.server.transport import LibraryFile

_OFFLINE_ATTRS = (
    FILE_ATTRIBUTE_OFFLINE,
    FILE_ATTRIBUTE_RECALL_ON_OPEN,
    FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
)
_CLOUD_REPARSE_TAG = 0x9000001A
_SYMLINK_TAG = 0xA000000C
_JUNCTION_TAG = 0xA0000003
_CloudStatKey = tuple[int, int, int, int, int]


def _cloud_stat_key(info: os.stat_result) -> _CloudStatKey:
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size, info.st_ctime_ns


def _fake_stat(base: os.stat_result, *, attrs: int = 0, tag: int = 0) -> Any:
    return SimpleNamespace(
        st_mode=base.st_mode,
        st_ino=base.st_ino,
        st_dev=base.st_dev,
        st_nlink=base.st_nlink,
        st_uid=base.st_uid,
        st_gid=base.st_gid,
        st_size=base.st_size,
        st_atime=base.st_atime,
        st_mtime=base.st_mtime,
        st_ctime=base.st_ctime,
        st_atime_ns=base.st_atime_ns,
        st_mtime_ns=base.st_mtime_ns,
        st_ctime_ns=base.st_ctime_ns,
        st_file_attributes=attrs,
        st_reparse_tag=tag,
    )


def _windows_entry_ids(result: Any) -> Any:
    """A DirEntry.stat(follow_symlinks=False) result as Windows reports it:
    from the directory listing, with st_ino and st_dev 0."""
    fields = {name: getattr(result, name) for name in dir(result) if name[:3] == "st_"}
    return SimpleNamespace(**{**fields, "st_ino": 0, "st_dev": 0})


class _DecoratedEntry:
    """Override stat() and delegate other members to the real entry."""

    def __init__(
        self,
        inner: os.DirEntry[str],
        stat_entry: Callable[[os.DirEntry[str], bool], Any],
    ) -> None:
        self._inner = inner
        self._stat_entry = stat_entry

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def stat(self, *, follow_symlinks: bool = True) -> Any:
        return self._stat_entry(self._inner, follow_symlinks)


class _DecoratedScandir:
    """os.scandir's iterator yielding _DecoratedEntry, usable both as a
    context manager and as an iterator, as os.walk and shutil.rmtree use it."""

    def __init__(
        self, inner: Any, stat_entry: Callable[[os.DirEntry[str], bool], Any]
    ) -> None:
        self._inner = inner
        self._stat_entry = stat_entry

    def __enter__(self) -> _DecoratedScandir:
        self._inner.__enter__()
        return self

    def __exit__(self, *exc_info: Any) -> Any:
        return self._inner.__exit__(*exc_info)

    def __iter__(self) -> _DecoratedScandir:
        return self

    def __next__(self) -> _DecoratedEntry:
        return _DecoratedEntry(next(self._inner), self._stat_entry)

    def close(self) -> None:
        self._inner.close()


def _patch_cloud_stats(
    monkeypatch: pytest.MonkeyPatch,
    offline: dict[_CloudStatKey, tuple[int, int]],
    *,
    windows_entry_ids: bool = False,
) -> None:
    """Simulate cloud attributes for the file generations marked offline.

    ``windows_entry_ids`` also zeroes DirEntry.stat's ids, as Windows does.
    """
    real_os_stat = os.stat
    real_path_stat = Path.stat
    real_path_lstat = Path.lstat
    real_scandir = os.scandir

    def _decorate(result: Any, *, key: _CloudStatKey | None = None) -> Any:
        flags = offline.get(_cloud_stat_key(result) if key is None else key)
        if flags is None:
            return result
        attrs, tag = flags
        return _fake_stat(result, attrs=attrs, tag=tag)

    def stat_entry(entry: os.DirEntry[str], follow_symlinks: bool) -> Any:
        result = entry.stat(follow_symlinks=follow_symlinks)
        info = result
        if sys.platform == "win32" and not result.st_ino:
            # Windows directory enumeration omits the file and volume IDs.
            info = real_os_stat(entry.path, follow_symlinks=follow_symlinks)
        key = _cloud_stat_key(info)
        if windows_entry_ids and not follow_symlinks:
            result = _windows_entry_ids(result)
        return _decorate(result, key=key)

    def fake_os_stat(path: Any, *args: Any, **kwargs: Any) -> Any:
        return _decorate(real_os_stat(path, *args, **kwargs))

    def fake_path_stat(self: Path, *args: Any, **kwargs: Any) -> Any:
        return _decorate(real_path_stat(self, *args, **kwargs))

    def fake_path_lstat(self: Path) -> Any:
        return _decorate(real_path_lstat(self))

    def wrapped_scandir(path: Any = ".") -> _DecoratedScandir:
        return _DecoratedScandir(real_scandir(path), stat_entry)

    monkeypatch.setattr(core_paths, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(os, "stat", fake_os_stat)
    monkeypatch.setattr(Path, "stat", fake_path_stat)
    monkeypatch.setattr(Path, "lstat", fake_path_lstat)
    monkeypatch.setattr(os, "scandir", wrapped_scandir)
    monkeypatch.setattr(os, "supports_fd", os.supports_fd | {wrapped_scandir})


def _forbid_reads(monkeypatch: pytest.MonkeyPatch, forbidden: set[Path]) -> list[str]:
    """Fail immediately if any code opens or reads bytes from ``forbidden``."""
    resolved = {p.resolve() for p in forbidden}
    real_open = builtins.open
    real_os_open = os.open
    real_read_bytes = Path.read_bytes
    real_zip = zipfile.ZipFile
    attempts: list[str] = []

    def _is_forbidden(candidate: Any) -> bool:
        if isinstance(candidate, (str, os.PathLike)):
            try:
                return Path(candidate).resolve() in resolved
            except OSError:
                return False
        return False

    def guarded_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        if _is_forbidden(file):
            attempts.append(f"open:{file}")
            raise AssertionError(f"Unexpected open() on online-only file: {file}")
        return real_open(file, *args, **kwargs)

    def guarded_os_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        dir_fd = kwargs.get("dir_fd")
        if dir_fd is None and _is_forbidden(path):
            attempts.append(f"os.open:{path}")
            raise AssertionError(f"Unexpected os.open() on online-only file: {path}")
        if (
            dir_fd is not None
            and isinstance(path, str)
            and any(item.name == path for item in forbidden)
            and not (flags & getattr(os, "O_DIRECTORY", 0))
        ):
            attempts.append(f"os.open(dir_fd):{path}")
            raise AssertionError(
                f"Unexpected dir_fd os.open() on online-only file: {path}"
            )
        return real_os_open(path, flags, *args, **kwargs)

    def guarded_read_bytes(self: Path) -> bytes:
        if _is_forbidden(self):
            attempts.append(f"read_bytes:{self}")
            raise AssertionError(f"Unexpected read_bytes() on online-only file: {self}")
        return real_read_bytes(self)

    def guarded_zip(file: Any, *args: Any, **kwargs: Any) -> Any:
        if _is_forbidden(file):
            attempts.append(f"ZipFile:{file}")
            raise AssertionError(f"Unexpected ZipFile() on online-only file: {file}")
        return real_zip(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded_open)
    monkeypatch.setattr(io, "open", guarded_open)
    monkeypatch.setattr(os, "open", guarded_os_open)
    monkeypatch.setattr(os, "supports_dir_fd", os.supports_dir_fd | {guarded_os_open})
    monkeypatch.setattr(Path, "read_bytes", guarded_read_bytes)
    monkeypatch.setattr(zipfile, "ZipFile", guarded_zip)
    return attempts


def test_2223_forbid_reads_catches_path_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sample = tmp_path / "cloud.txt"
    sample.write_text("data", encoding="utf-8")
    attempts = _forbid_reads(monkeypatch, {sample})
    with pytest.raises(AssertionError, match="Unexpected open"):
        with sample.open("rb"):
            pass
    assert len(attempts) == 1


# --- Core helper tests --------------------------------------------------------


@pytest.mark.parametrize("offline_attr", _OFFLINE_ATTRS)
def test_2223_is_cloud_offline_detects_regular_files_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, offline_attr: int
) -> None:
    sample = tmp_path / "sample.bam"
    sample.write_bytes(b"data")
    folder = tmp_path / "folder"
    folder.mkdir()

    # Real POSIX stat_result has no st_file_attributes; path helper is a POSIX no-op.
    monkeypatch.setattr(core_paths, "sys", SimpleNamespace(platform="linux"))
    assert is_cloud_offline(sample.stat()) is False
    assert is_cloud_offline_path(sample) is False

    monkeypatch.setattr(core_paths, "sys", SimpleNamespace(platform="win32"))
    assert is_cloud_offline(_fake_stat(sample.stat(), attrs=offline_attr)) is True
    assert is_cloud_offline(_fake_stat(sample.stat(), attrs=0)) is False
    # Partly synced directories carry offline/recall attributes; never flag them.
    assert is_cloud_offline(_fake_stat(folder.stat(), attrs=offline_attr)) is False


def test_patch_cloud_stats_does_not_mark_recreated_file_with_reused_inode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sample = tmp_path / "sample.fai"
    sample.write_bytes(b"old")
    os.utime(sample, (1_000_000_000, 1_000_000_000))
    original = sample.stat()
    real_stat = os.stat
    recreated = False

    def stat_with_inode_reuse(path: Any, *args: Any, **kwargs: Any) -> Any:
        result = real_stat(path, *args, **kwargs)
        if recreated and path == sample:
            # Force inode reuse without depending on the runner's allocator.
            result = _fake_stat(result)
            result.st_ino = original.st_ino
        return result

    monkeypatch.setattr(os, "stat", stat_with_inode_reuse)
    _patch_cloud_stats(
        monkeypatch,
        {_cloud_stat_key(original): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)},
    )
    assert is_cloud_offline_path(sample)

    sample.unlink()
    sample.write_bytes(b"new")
    recreated = True
    assert (sample.stat().st_dev, sample.stat().st_ino) == (
        original.st_dev,
        original.st_ino,
    )
    assert not is_cloud_offline_path(sample)


def test_2223_is_cloud_offline_path_follows_symlinks_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "target.txt"
    target.write_text("hello", encoding="utf-8")
    link = tmp_path / "link.txt"
    link.symlink_to(target)

    _patch_cloud_stats(
        monkeypatch,
        {_cloud_stat_key(target.stat()): (FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS, 0)},
    )
    assert is_cloud_offline_path(link) is True
    assert is_cloud_offline_path(link, follow_symlinks=False) is False


def test_2223_is_reparse_link_allows_cloud_reparse_and_rejects_links(
    tmp_path: Path,
) -> None:
    sample = tmp_path / "sample.bam"
    sample.write_bytes(b"data")
    base = sample.stat()
    reparse = stat.FILE_ATTRIBUTE_REPARSE_POINT

    assert (
        is_reparse_link(_fake_stat(base, attrs=reparse, tag=_CLOUD_REPARSE_TAG))
        is False
    )
    assert is_reparse_link(_fake_stat(base, attrs=reparse, tag=0)) is True
    assert is_reparse_link(_fake_stat(base, attrs=reparse, tag=_SYMLINK_TAG)) is True
    assert is_reparse_link(_fake_stat(base, attrs=reparse, tag=_JUNCTION_TAG)) is True


# --- My Genomes tests ---------------------------------------------------------


def _write_23andme(path: Path) -> Path:
    rows = "".join(f"rs{i}\t1\t{100 + i}\tAA\n" for i in range(10))
    path.write_text(
        "# This data file generated by 23andMe\n"
        "# rsid\tchromosome\tposition\tgenotype\n" + rows,
        encoding="utf-8",
    )
    return path


def _write_mtdna_fasta(path: Path) -> Path:
    path.write_text(">chrM\n" + ("A" * 16569) + "\n", encoding="utf-8")
    return path


@pytest.mark.parametrize("offline_attr", _OFFLINE_ATTRS)
def test_2223_mygenomes_never_reads_online_only_files_or_symlink_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, offline_attr: int
) -> None:
    txt = _write_23andme(tmp_path / "23andme.txt")
    zipped = tmp_path / "archive.zip"
    with zipfile.ZipFile(zipped, "w") as archive:
        archive.writestr("sample.vcf", "##fileformat=VCFv4.2\n")
    fasta = _write_mtdna_fasta(tmp_path / "mtdna.fa")
    bam = tmp_path / "sample.bam"
    bam.write_bytes(b"\x1f\x8b" + b"\0" * 64)
    vcf = tmp_path / "sample.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\n",
        encoding="utf-8",
    )

    fasta_link = tmp_path / "link_mtdna.fa"
    fasta_link.symlink_to(fasta)
    txt_link = tmp_path / "link_23andme.txt"
    txt_link.symlink_to(txt)

    online_files = {txt, zipped, fasta, bam, vcf}
    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(p.stat()): (offline_attr, _CLOUD_REPARSE_TAG)
            for p in online_files
        },
    )
    attempts = _forbid_reads(monkeypatch, online_files | {fasta_link, txt_link})

    # Safe extensions keep their role; .txt/.zip stay "other" (unknown).
    assert classify(bam) == ("alignment", False)
    assert classify(vcf) == ("vcf", False)
    assert classify(txt) == ("other", False)
    assert classify(zipped) == ("other", False)
    assert classify(txt_link) == ("other", False)

    assert microarray_vendor(txt) is None
    assert microarray_vendor(txt_link) is None
    assert mtdna_fasta_build(fasta) is None
    assert mtdna_fasta_build(fasta_link) is None
    assert file_facts(bam, "alignment") == {}
    assert file_facts(vcf, "vcf") == {}
    assert file_facts(fasta, "fasta") == {}
    assert file_facts(txt, "microarray") == {}
    assert fingerprint(bam) is None
    assert file_fingerprint(bam) is None
    assert attempts == []


def test_2223_mygenomes_summary_lists_online_only_and_skips_workspace_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = tmp_path / "library"
    entry = create_entry("Alice", "genome", lib)
    bam = entry.folder / "alice.bam"
    bam.write_bytes(b"bamdata")
    txt = entry.folder / "notes.txt"
    _write_23andme(txt)
    ws = SampleWorkspace(entry.folder)
    ws.path.write_text(
        'schema = "wgsextract.sample/1"\n[override]\nsex = "Female"\n', encoding="utf-8"
    )

    online = {bam, txt, ws.path, entry.config_path}
    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(p.stat()): (
                FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
                _CLOUD_REPARSE_TAG,
            )
            for p in online
        },
    )
    attempts = _forbid_reads(monkeypatch, online)

    loaded_entries = entries(lib)
    assert len(loaded_entries) == 1
    loaded = loaded_entries[0]
    assert loaded.name == "Alice"
    views = entry_files(loaded)
    by_name = {v.file.path.name: v for v in views}
    assert set(by_name) == {"alice.bam", "notes.txt"}
    assert by_name["alice.bam"].online_only is True
    assert by_name["alice.bam"].file.role == "alignment"
    assert by_name["alice.bam"].to_json()["online_only"] is True
    assert by_name["notes.txt"].online_only is True
    assert by_name["notes.txt"].file.role == "other"

    row = summary(loaded, views)
    assert row["files"] == 2
    assert row["sex"] == ""

    # Exercise the real `mygenomes list` CLI path through entries() -> load_entry().
    out = io.StringIO()
    with (
        redirect_stdout(out),
        patch.object(
            sys,
            "argv",
            [
                "wgsextract",
                "--json",
                "mygenomes",
                "list",
                "--mygenomes-library",
                str(lib),
            ],
        ),
    ):
        main()
    payload = json.loads(out.getvalue())
    listed = payload["details"]["entries"]
    assert len(listed) == 1
    assert listed[0]["name"] == "Alice"
    assert listed[0]["files"] == 2
    assert listed[0]["sex"] == ""

    # Saving must refuse to overwrite an online-only genome-config.toml.
    with pytest.raises(UsageError, match=r"genome-config\.toml"):
        loaded.save()
    assert attempts == []


def test_2223_mygenomes_add_refuses_online_only_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = tmp_path / "library"
    entry = create_entry("Bob", "genome", lib)
    bam = tmp_path / "bob.bam"
    bam.write_bytes(b"bamdata")
    txt = _write_23andme(tmp_path / "bob_23andme.txt")
    link = tmp_path / "bob_link.txt"
    link.symlink_to(txt)

    online = {bam, txt}
    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(p.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)
            for p in online
        },
    )
    attempts = _forbid_reads(monkeypatch, online | {link})

    with pytest.raises(
        UsageError, match=r"Make bob\.bam available on this device first"
    ):
        catalog_file(bam, lib)
    with pytest.raises(
        UsageError, match=r"Make bob_link\.txt available on this device first"
    ):
        catalog_file(link, lib)

    # CLI `mygenomes add` refuses both direct file add and `--entry` add.
    for argv in (
        ["--json", "mygenomes", "add", str(txt), "--mygenomes-library", str(lib)],
        [
            "--json",
            "mygenomes",
            "add",
            "--entry",
            entry.id,
            str(bam),
            "--mygenomes-library",
            str(lib),
        ],
    ):
        out = io.StringIO()
        code = 0
        with redirect_stdout(out), patch.object(sys, "argv", ["wgsextract", *argv]):
            try:
                main()
            except SystemExit as exc:
                code = int(exc.code or 0)
        assert code != 0
        assert "available on this device first" in out.getvalue()
    assert attempts == []


# --- Server library tests -----------------------------------------------------


@pytest.mark.parametrize("offline_attr", _OFFLINE_ATTRS)
def test_2223_scan_library_lists_online_only_files_without_reading_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, offline_attr: int
) -> None:
    person = tmp_path / "Alice"
    person.mkdir()
    bam = person / "alice.bam"
    bam.write_bytes(b"bamdata")
    vcf = person / "alice.vcf.gz"
    vcf.write_bytes(b"vcfdata")
    txt = _write_23andme(person / "23andme.txt")
    zipped = person / "genome_alice.zip"
    zipped.write_bytes(b"zipdata")
    ws = person / "wgsextract.sample.toml"
    ws.write_text(
        'schema = "wgsextract.sample/1"\n[override]\nsex = "Female"\n', encoding="utf-8"
    )

    # Simulate a partly synced OneDrive folder carrying offline + cloud reparse tag.
    reparse = stat.FILE_ATTRIBUTE_REPARSE_POINT
    online = {bam, vcf, txt, zipped, ws}
    inodes = {
        _cloud_stat_key(person.stat()): (reparse | offline_attr, _CLOUD_REPARSE_TAG),
        **{
            _cloud_stat_key(p.stat()): (reparse | offline_attr, _CLOUD_REPARSE_TAG)
            for p in online
        },
    }
    _patch_cloud_stats(monkeypatch, inodes)
    attempts = _forbid_reads(monkeypatch, online)

    scanned = scan_library(PathGuard([tmp_path]))
    assert len(scanned.people) == 1
    files = {f["name"]: f for f in scanned.people[0]["files"]}
    # Safe extensions keep their kind; online-only .txt/.zip are listed as unknown.
    assert set(files) == {
        "alice.bam",
        "alice.vcf.gz",
        "23andme.txt",
        "genome_alice.zip",
    }
    assert files["alice.bam"]["kind"] == "BAM"
    assert files["alice.bam"]["status"] == "online_only"
    assert "sex" not in files["alice.bam"]
    assert files["alice.vcf.gz"]["kind"] == "VCF"
    assert files["alice.vcf.gz"]["status"] == "online_only"
    assert files["23andme.txt"]["kind"] == "unknown"
    assert files["23andme.txt"]["status"] == "online_only"
    assert files["genome_alice.zip"]["kind"] == "unknown"
    assert files["genome_alice.zip"]["status"] == "online_only"
    assert attempts == []


def test_2223_scan_library_handles_windows_lstat_zero_reparse_tag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When DirEntry.stat reports a cloud reparse tag but lstat zeroes it, keep listing."""
    person = tmp_path / "Dana"
    person.mkdir()
    cram = person / "dana.cram"
    cram.write_bytes(b"cramdata")
    reparse = stat.FILE_ATTRIBUTE_REPARSE_POINT
    attrs = reparse | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS

    _patch_cloud_stats(
        monkeypatch,
        {_cloud_stat_key(cram.stat()): (attrs, _CLOUD_REPARSE_TAG)},
        windows_entry_ids=True,
    )
    # Force the Windows lstat path while mocking lstat leaving st_reparse_tag == 0.
    real_lstat = os.lstat

    def zero_tag_lstat(self: Path) -> Any:
        info = real_lstat(self)
        if self == cram:
            return _fake_stat(info, attrs=attrs, tag=0)
        return info

    monkeypatch.setattr(
        server_library,
        "sys",
        SimpleNamespace(platform="win32", float_info=sys.float_info),
    )
    monkeypatch.setattr(Path, "lstat", zero_tag_lstat)
    attempts = _forbid_reads(monkeypatch, {cram})

    scanned = scan_library(PathGuard([tmp_path]))
    assert len(scanned.people) == 1
    assert scanned.people[0]["files"][0]["name"] == "dana.cram"
    assert scanned.people[0]["files"][0]["status"] == "online_only"
    assert attempts == []


def test_2223_browse_and_opened_genome_never_read_online_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bam = tmp_path / "cloud.bam"
    bam.write_bytes(b"bamdata")
    txt = _write_23andme(tmp_path / "cloud.txt")
    zipped = tmp_path / "genome_cloud.zip"
    zipped.write_bytes(b"zipdata")
    online = {bam, txt, zipped}
    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(p.stat()): (
                FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
                _CLOUD_REPARSE_TAG,
            )
            for p in online
        },
    )
    attempts = _forbid_reads(monkeypatch, online)

    guard = PathGuard([tmp_path])
    root_id = browse(guard, "", "")["entries"][0]["root"]
    listing = browse(guard, root_id, "")
    by_name = {entry["name"]: entry for entry in listing["entries"]}
    assert set(by_name) == {"cloud.bam", "cloud.txt", "genome_cloud.zip"}
    assert by_name["cloud.bam"]["kind"] == "BAM"
    assert by_name["cloud.bam"].get("online_only") is True
    assert "file_version" not in by_name["cloud.bam"]
    assert by_name["cloud.txt"]["kind"] == "unknown"
    assert by_name["cloud.txt"].get("online_only") is True
    assert "file_version" not in by_name["cloud.txt"]
    assert by_name["genome_cloud.zip"]["kind"] == "unknown"
    assert by_name["genome_cloud.zip"].get("online_only") is True
    assert "file_version" not in by_name["genome_cloud.zip"]

    with pytest.raises(RequestError) as exc_info:
        with opened_genome(guard, root_id, "cloud.bam"):
            pass
    assert exc_info.value.status == 409
    assert exc_info.value.code == "file_online_only"
    assert str(exc_info.value) == online_only_message(bam)
    assert attempts == []


def test_2223_browse_lists_hydrated_cloud_file_with_zero_lstat_reparse_tag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hydrated cloud file whose lstat zeroes st_reparse_tag stays listed & openable."""
    bam = tmp_path / "hydrated.bam"
    bam.write_bytes(b"hydrated-bam-bytes")
    reparse = stat.FILE_ATTRIBUTE_REPARSE_POINT
    ino = bam.stat().st_ino

    real_os_stat = os.stat
    real_path_lstat = Path.lstat
    real_scandir = os.scandir

    def _zero_tag_stat(result: os.stat_result) -> Any:
        if result.st_ino == ino:
            return _fake_stat(result, attrs=reparse, tag=0)
        return result

    def _cloud_entry_stat(entry: os.DirEntry[str], follow_symlinks: bool) -> Any:
        result = entry.stat(follow_symlinks=follow_symlinks)
        inode = result.st_ino if follow_symlinks else entry.inode()
        if not follow_symlinks:
            result = _windows_entry_ids(result)
        if inode == ino:
            return _fake_stat(result, attrs=reparse, tag=_CLOUD_REPARSE_TAG)
        return result

    def wrapped_scandir(path: Any = ".") -> _DecoratedScandir:
        return _DecoratedScandir(real_scandir(path), _cloud_entry_stat)

    monkeypatch.setattr(
        os, "stat", lambda p, *a, **kw: _zero_tag_stat(real_os_stat(p, *a, **kw))
    )
    monkeypatch.setattr(
        Path, "lstat", lambda self: _zero_tag_stat(real_path_lstat(self))
    )
    monkeypatch.setattr(os, "scandir", wrapped_scandir)
    monkeypatch.setattr(os, "supports_fd", os.supports_fd | {wrapped_scandir})

    guard = PathGuard([tmp_path])
    root_id = browse(guard, "", "")["entries"][0]["root"]
    listing = browse(guard, root_id, "")
    by_name = {entry["name"]: entry for entry in listing["entries"]}
    assert set(by_name) == {"hydrated.bam"}
    assert by_name["hydrated.bam"]["kind"] == "BAM"
    assert not by_name["hydrated.bam"].get("online_only")
    assert "file_version" in by_name["hydrated.bam"]

    with opened_genome(guard, root_id, "hydrated.bam") as (selected, _stream):
        assert selected.kind == "BAM"
        assert selected.file_version == by_name["hydrated.bam"]["file_version"]


def test_2223_add_readiness_and_sex_screen_skip_online_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bam = tmp_path / "sample.bam"
    bam.write_bytes(b"bamdata")
    bai = tmp_path / "sample.bam.bai"
    bai.write_bytes(b"baidata")
    _patch_cloud_stats(
        monkeypatch,
        {_cloud_stat_key(bam.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)},
    )
    attempts = _forbid_reads(monkeypatch, {bam, bai})

    guard = PathGuard([tmp_path])
    stamp = file_stamp(bam.lstat())
    file: LibraryFile = {
        "id": "a" * 64,
        "name": bam.name,
        "kind": "BAM",
        "size_bytes": 7,
        "status": "ready",
    }
    verdicts = VariantVerdicts(tmp_path / "verdicts.json")
    assert (
        add_readiness(file, bam, stamp, guard, guard, variant_verdicts=verdicts) is None
    )
    assert file["status"] == "online_only"
    assert "readiness" not in file

    screen = LibrarySexScreen(tmp_path / "sex-cache")
    try:
        file_ready: LibraryFile = {
            "id": "b" * 64,
            "name": bam.name,
            "kind": "BAM",
            "size_bytes": 7,
            "status": "ready",
        }
        snapshot = LibrarySexSnapshot()
        screen.add(
            file_ready,
            bam,
            stamp,
            guard,
            snapshot=snapshot,
            scanned_workspace=None,
        )
        assert file_ready["status"] == "online_only"
        assert "sex_pending" not in file_ready
        assert not screen._pending
    finally:
        screen.close()
    assert attempts == []


def test_2223_vcf_same_contents_skips_online_only_without_poisoning_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "calls.vcf"
    body = b"##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
    source.write_bytes(body)
    copy = tmp_path / "calls.vcf.gz"
    with gzip.open(copy, "wb") as stream:
        stream.write(body)

    src_stamp = file_stamp(source.lstat())
    copy_stamp = file_stamp(copy.lstat())

    offline = {
        _cloud_stat_key(source.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)
    }
    _patch_cloud_stats(monkeypatch, offline)
    attempts = _forbid_reads(monkeypatch, {source, copy})
    library_vcf_copies._compare_local_contents.cache_clear()

    assert (
        library_vcf_copies._same_contents(source, copy, src_stamp, copy_stamp) is False
    )
    assert attempts == []

    # After hydration (same stamp, offline flag cleared), the cache is not poisoned.
    offline.clear()
    monkeypatch.undo()
    assert (
        library_vcf_copies._same_contents(source, copy, src_stamp, copy_stamp) is True
    )


def test_2223_catalog_dictionary_checksums_skips_online_only_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dict_path = tmp_path / "ref.dict"
    dict_path.write_text(
        "@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:100\tM5:0123456789abcdef0123456789abcdef\n",
        encoding="utf-8",
    )
    offline = {
        _cloud_stat_key(dict_path.stat()): (
            FILE_ATTRIBUTE_RECALL_ON_OPEN,
            _CLOUD_REPARSE_TAG,
        )
    }
    _patch_cloud_stats(monkeypatch, offline)
    attempts = _forbid_reads(monkeypatch, {dict_path})
    library_catalog._read_checksums.cache_clear()

    with read_scope.limited_to(lambda p: True):
        assert library_catalog._dictionary_checksums(dict_path) is None
    assert attempts == []

    # After hydration, checksums compute normally.
    offline.clear()
    monkeypatch.undo()
    with read_scope.limited_to(lambda p: True):
        assert library_catalog._dictionary_checksums(dict_path) is not None


def test_2223_alignment_verification_cache_skips_online_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bam = tmp_path / "sample.bam"
    bam.write_bytes(b"not-even-a-bam")
    stamp = file_stamp(bam.lstat())
    identity = LibraryIdentity.from_stamp(bam, stamp)
    assert identity is not None
    evidence = AlignmentEvidence(identity, "wgse-fp1:deadbeef", "bam")

    _patch_cloud_stats(
        monkeypatch,
        {_cloud_stat_key(bam.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)},
    )
    attempts = _forbid_reads(monkeypatch, {bam})

    cache = AlignmentVerificationCache()
    cache.retain([identity])
    assert cache.matches(evidence, lambda p, _e: p) is False
    # Must not poison cache while online-only.
    assert evidence not in cache._entries
    assert attempts == []


def test_2223_preflight_skips_online_only_input_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.server.jobs import JobManager
    from wgsextract_cli.server.operations import find
    from wgsextract_cli.server.preflight import inspect_submission

    bam = tmp_path / "cloud.bam"
    bam.write_bytes(b"not-hydrated")
    _patch_cloud_stats(
        monkeypatch,
        {_cloud_stat_key(bam.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)},
    )
    attempts = _forbid_reads(monkeypatch, {bam})

    guard = PathGuard([tmp_path])
    manager = JobManager(tmp_path / "state", config_path=tmp_path / "config.toml")
    try:
        submission = manager.prepare_submission(
            find("info"), {"input": str(bam), "outdir": str(tmp_path / "out")}, guard
        )
        inspection = inspect_submission("info", submission, guard)
        assert inspection.checked == {}
        assert any(
            d["code"] == "input_online_only"
            and d["severity"] == "warning"
            and online_only_message(bam) in d["message"]
            for d in inspection.diagnostics
        )
    finally:
        manager.shutdown()
    assert attempts == []


def test_2223_coverage_results_and_registry_snapshot_skip_online_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.server.coverage_results import _bands_bytes, current_digest
    from wgsextract_cli.server.library_registry import LibraryRegistry

    person = tmp_path / "Evelyn"
    person.mkdir()
    bam = person / "evelyn.bam"
    bam.write_bytes(b"bamdata")
    bands = person / "evelyn.bands.tsv"
    bands.write_bytes(b"chrom\tstart\tend\tdepth\nchr1\t0\t100\t30\n")

    bam_stamp = file_stamp(bam.lstat())
    bam_id = LibraryIdentity.from_stamp(bam, bam_stamp)
    assert bam_id is not None
    bands_info = bands.lstat()
    bands_record: dict[str, object] = {
        "path": str(bands),
        "size": bands_info.st_size,
        "mtime": bands_info.st_mtime_ns,
        "fingerprint": "wgse-fp1:" + ("a" * 64),
    }

    online = {bam, bands}
    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(p.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)
            for p in online
        },
    )
    attempts = _forbid_reads(monkeypatch, online)

    assert current_digest(bam_id, lambda p, _e: p) is None
    assert _bands_bytes(bands_record, lambda p, _e: p) is None

    guard = PathGuard([tmp_path])
    coverage_calls: list[set[LibraryIdentity]] = []
    registry = LibraryRegistry(tmp_path / "state" / "library.json")
    try:
        snapshot = registry.snapshot(
            guard,
            guard,
            include_unlisted=True,
            results=lambda _ids: [],
            coverage=lambda ids: (coverage_calls.append(set(ids)), {})[1],
        )
    finally:
        registry.close()

    assert len(snapshot["people"]) == 1
    assert snapshot["people"][0]["files"][0]["name"] == "evelyn.bam"
    assert snapshot["people"][0]["files"][0]["status"] == "online_only"
    assert coverage_calls == [set()]
    assert attempts == []


def test_2223_registry_preserves_assignments_and_visibility_when_online_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.server.library_registry import LibraryRegistry

    scan_root = tmp_path / "library"
    scan_root.mkdir()
    browse_root = tmp_path / "extra"
    browse_root.mkdir()
    in_scan = scan_root / "inside.bam"
    in_scan.write_bytes(b"inside-bam-data")
    out_of_scan = browse_root / "outside.bam"
    out_of_scan.write_bytes(b"outside-bam-data")
    hidden_outside = browse_root / "hidden.bam"
    hidden_outside.write_bytes(b"hidden-bam-data")

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    scan_guard = PathGuard([scan_root])
    browse_guard = PathGuard([scan_root, browse_root])
    registry = LibraryRegistry(state_dir / "library.json")
    try:
        # Register both local files to a named person and unlist a third outside scan.
        snap = registry.snapshot(
            scan_guard, browse_guard, include_unlisted=True, results=lambda _ids: []
        )
        roots = {
            entry["name"]: entry["root"]
            for entry in browse(browse_guard, "", "")["entries"]
        }
        inside_entry = browse(browse_guard, roots["library"], "")["entries"][0]
        inside_fv = inside_entry.get("file_version")
        assert inside_fv is not None
        reg1 = registry.register(
            {
                "version": snap["version"],
                "root": inside_entry["root"],
                "path": inside_entry["path"],
                "file_version": inside_fv,
                "name": "Clara",
            },
            scan_guard,
            browse_guard,
        )
        v1 = reg1.get("version")
        assert v1 is not None
        extra_entries = {
            e["name"]: e for e in browse(browse_guard, roots["extra"], "")["entries"]
        }
        outside_fv = extra_entries["outside.bam"].get("file_version")
        hidden_fv = extra_entries["hidden.bam"].get("file_version")
        assert outside_fv is not None and hidden_fv is not None
        reg2 = registry.register(
            {
                "version": v1,
                "root": extra_entries["outside.bam"]["root"],
                "path": extra_entries["outside.bam"]["path"],
                "file_version": outside_fv,
                "person_id": reg1["person_id"],
            },
            scan_guard,
            browse_guard,
        )
        v2 = reg2.get("version")
        assert v2 is not None
        reg3 = registry.register(
            {
                "version": v2,
                "root": extra_entries["hidden.bam"]["root"],
                "path": extra_entries["hidden.bam"]["path"],
                "file_version": hidden_fv,
                "person_id": reg1["person_id"],
            },
            scan_guard,
            browse_guard,
        )
        v3 = reg3.get("version")
        assert v3 is not None
        registry.set_visibility(reg3["file_id"], v3, False, scan_guard, browse_guard)

        # Now evict all three files to online-only placeholders.
        online = {in_scan, out_of_scan, hidden_outside}
        _patch_cloud_stats(
            monkeypatch,
            {
                _cloud_stat_key(p.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)
                for p in online
            },
        )
        attempts = _forbid_reads(monkeypatch, online)

        after = registry.snapshot(
            scan_guard, browse_guard, include_unlisted=True, results=lambda _ids: []
        )
        assert len(after["people"]) == 1
        assert after["people"][0]["name"] == "Clara"
        clara_files = {f["name"]: f for f in after["people"][0]["files"]}
        assert set(clara_files) == {"inside.bam", "outside.bam"}
        assert clara_files["inside.bam"]["status"] == "online_only"
        assert clara_files["outside.bam"]["status"] == "online_only"
        unlisted = {f["name"]: f for f in after["unlisted"]}
        assert set(unlisted) == {"hidden.bam"}
        assert unlisted["hidden.bam"]["status"] == "online_only"

        # New registration of an online-only file still refuses with 409.
        with pytest.raises(RequestError) as exc_info:
            registry.register(
                {
                    "version": after["version"],
                    "root": inside_entry["root"],
                    "path": inside_entry["path"],
                    "file_version": inside_fv,
                    "name": "Other",
                },
                scan_guard,
                browse_guard,
            )
        assert exc_info.value.status == 409
        assert exc_info.value.code == "file_online_only"
        assert attempts == []
    finally:
        registry.close()


def _write_minimal_bam(path: Path) -> Path:
    header = b"@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:1000\n"
    raw = b"BAM\x01" + struct.pack("<i", len(header)) + header + struct.pack("<i", 1)
    raw += struct.pack("<i", 5) + b"chr1\x00" + struct.pack("<i", 1000)
    compressor = zlib.compressobj(level=6, method=zlib.DEFLATED, wbits=-15)
    cdata = compressor.compress(raw) + compressor.flush()
    bsize = 18 + len(cdata) + 8 - 1
    bgzf_header = (
        b"\x1f\x8b\x08\x04\x00\x00\x00\x00\x00\xff\x06\x00BC\x02\x00"
        + struct.pack("<H", bsize)
    )
    trailer = struct.pack("<II", zlib.crc32(raw) & 0xFFFFFFFF, len(raw) & 0xFFFFFFFF)
    eof = b"\x1f\x8b\x08\x04\x00\x00\x00\x00\x00\xff\x06\x00BC\x02\x00\x1b\x00\x03\x00\x00\x00\x00\x00\x00\x00\x00\x00"
    path.write_bytes(bgzf_header + cdata + trailer + eof)
    return path


def test_2223_preflight_y_lineage_skips_online_only_vcf_with_local_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.server.jobs import JobManager
    from wgsextract_cli.server.preflight import estimate

    sample_dir = tmp_path / "Sample"
    sample_dir.mkdir()
    ws = SampleWorkspace(sample_dir)
    ws.path.write_text('schema = "wgsextract.sample/1"\n', encoding="utf-8")
    vcf = sample_dir / "cloud.vcf.gz"
    vcf.write_bytes(b"not-hydrated-vcf")
    _patch_cloud_stats(
        monkeypatch,
        {_cloud_stat_key(vcf.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)},
    )
    attempts = _forbid_reads(monkeypatch, {vcf})

    guard = PathGuard([tmp_path])
    manager = JobManager(tmp_path / "state", config_path=tmp_path / "config.toml")
    try:
        result = estimate(
            {
                "op": "lineage/y",
                "params": {"input": str(vcf), "outdir": str(tmp_path / "out")},
            },
            guard,
            manager,
        )
        assert any(
            d["code"] == "input_online_only"
            and d["severity"] == "warning"
            and d.get("path") == str(vcf)
            for d in result["diagnostics"]
        )
    finally:
        manager.shutdown()
    assert attempts == []


def test_2223_preflight_skips_online_only_index_sidecar_for_local_bam(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.server.jobs import JobManager
    from wgsextract_cli.server.preflight import estimate

    bam = _write_minimal_bam(tmp_path / "local.bam")
    bai = tmp_path / "local.bam.bai"
    bai.write_bytes(b"BAI\x01offline-index")
    _patch_cloud_stats(
        monkeypatch,
        {_cloud_stat_key(bai.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)},
    )
    attempts = _forbid_reads(monkeypatch, {bai})

    guard = PathGuard([tmp_path])
    manager = JobManager(tmp_path / "state", config_path=tmp_path / "config.toml")
    try:
        result = estimate(
            {
                "op": "info",
                "params": {"input": str(bam), "outdir": str(tmp_path / "out")},
            },
            guard,
            manager,
        )
        assert any(
            d["code"] == "input_online_only"
            and d["severity"] == "warning"
            and d.get("path") == str(bai)
            and online_only_message(bai) in d["message"]
            for d in result["diagnostics"]
        )
    finally:
        manager.shutdown()
    assert attempts == []


def test_2223_viewer_reference_refuses_online_only_track_and_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = (
        Path(__file__).resolve().parents[1]
        / "gui"
        / "examples"
        / "WGSExtract"
        / "scripts"
        / "viewer_reference.py"
    )
    spec = importlib.util.spec_from_file_location("viewer_reference_test", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    config = tmp_path / "config.toml"
    config.write_text("", encoding="utf-8")
    bam = _write_minimal_bam(tmp_path / "track.bam")
    bai = tmp_path / "track.bam.bai"
    bai.write_bytes(b"BAI\x01")

    offline: dict[_CloudStatKey, tuple[int, int]] = {
        _cloud_stat_key(bam.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)
    }
    _patch_cloud_stats(monkeypatch, offline)
    attempts = _forbid_reads(monkeypatch, {bam, bai})
    assert module.resolve_reference(str(bam), str(config)) == {
        "problem": "trackOnlineOnly",
        "fileName": "track.bam",
        "onlineOnlyPaths": [str(bam)],
    }
    assert attempts == []

    # Local BAM with an online-only .bai sidecar is also refused without reading bytes.
    offline.clear()
    offline[_cloud_stat_key(bai.stat())] = (
        FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
        _CLOUD_REPARSE_TAG,
    )
    assert module.resolve_reference(str(bam), str(config)) == {
        "problem": "trackOnlineOnly",
        "fileName": "track.bam.bai",
        "onlineOnlyPaths": [str(bai)],
    }
    assert attempts == []

"""Unit tests for FolderScope UNC share containment and intra-root symlink safety (#2654)."""

from __future__ import annotations

import ntpath
import os
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from wgsextract_cli.core import folder_scope
from wgsextract_cli.core.folder_scope import (
    FolderScope,
    authorize_link_hop,
    is_device_path,
    is_disallowed_root_path,
    is_network_path,
    is_unc_share_path,
    path_in_root,
)


class _RecordingFlavour:
    """Windows path rules on any OS, recording what would touch the disk."""

    def __init__(self) -> None:
        self.opened: list[str] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(ntpath, name)

    def abspath(self, path: str) -> str:
        assert ntpath.isabs(path), path  # else it would read the working folder
        return ntpath.normpath(path)

    def realpath(self, path: str) -> str:
        self.opened.append(path)
        return ntpath.normpath(path)


@pytest.mark.parametrize(
    "path",
    [
        r"\\.\PhysicalDrive0",
        r"\\.\pipe\wgse",
        r"\\?\GLOBALROOT\Device\Harddisk0",
        r"\\?\UNC\server\share\genomes",
        r"\\?\C:\data\sample.bam",
        r"\??\UNC\server\share\genomes",
        "//./PhysicalDrive0",
        "//?/GLOBALROOT/Device/Harddisk0",
        r"\\.",
        r"\\?",
        r"\??",
    ],
)
def test_2654_device_paths_are_always_disallowed(path: str) -> None:
    assert is_device_path(path)
    assert is_disallowed_root_path(path)
    assert not is_unc_share_path(path)


@pytest.mark.parametrize(
    "path",
    [
        r"\\server\share",
        r"\\server\share\\",
        r"\\server\share\genomes",
        r"\\192.168.1.10\nas\wgs",
        "//server/share",
        "//server/share/genomes",
    ],
)
def test_2654_valid_unc_share_paths_are_recognized(path: str) -> None:
    assert is_network_path(path)
    assert is_unc_share_path(path)
    assert not is_device_path(path)
    assert not is_disallowed_root_path(path)


@pytest.mark.parametrize(
    "path",
    [
        r"\\server",
        r"\\server\\",
        "//server",
        "//server/",
        r"\\\server\share",
        r"\/server/share/genomes",
        r"\\server\..",
        r"\\..\share",
        r"\\server\.",
        r"\\server\share:stream",
    ],
)
def test_2654_malformed_or_server_only_unc_paths_are_disallowed(path: str) -> None:
    assert not is_unc_share_path(path)
    assert is_disallowed_root_path(path)


def test_2654_explicitly_configured_unc_root_is_admitted_and_confined() -> None:
    flavour = _RecordingFlavour()
    root = r"\\server\share\genomes"
    scope = FolderScope([root], pathmod=flavour)
    assert flavour.opened == [root]
    assert scope.roots == (Path(root),)

    # Paths strictly inside the configured UNC root are admitted (UNC share
    # authority is compared case-insensitively per Windows rules).
    for allowed in (
        r"\\server\share\genomes",
        r"\\server\share\genomes\sample.bam",
        r"\\SERVER\SHARE\genomes\nested\a.cram",
        "//server/share/genomes/sub/b.vcf.gz",
    ):
        assert scope.refusal(allowed) is None, allowed
        assert scope.allows(allowed), allowed

    opened_before = list(flavour.opened)
    # Sibling share, sibling directory, other server, parent traversal, server-only,
    # mixed slashes, and device namespaces are refused BEFORE touching the filesystem.
    for refused in (
        r"\\server\other-share\genomes\a.bam",
        r"\\server\share\other\a.bam",
        r"\\server\share\genomes-extra\a.bam",
        r"\\server\share\genomes\..\other\a.bam",
        r"\\host\share\genomes\a.bam",
        r"\\server",
        r"\\server\\",
        r"\/server/share/genomes/a.bam",
        r"\\?\UNC\server\share\genomes\a.bam",
        r"\\.\PhysicalDrive0",
        r"\\?\GLOBALROOT\Device\Harddisk0",
        r"\??\UNC\server\share\genomes\a.bam",
    ):
        assert scope.refusal(refused) == "outside", refused
        assert not scope.allows(refused), refused
    assert flavour.opened == opened_before


def test_2654_unc_share_root_without_subdir_confines_to_that_share() -> None:
    flavour = _RecordingFlavour()
    scope = FolderScope([r"\\server\dna\\"], pathmod=flavour)
    assert scope.allows(r"\\server\dna")
    assert scope.allows(r"\\server\dna\alice.bam")
    assert not scope.allows(r"\\server\dna2\alice.bam")
    assert not scope.allows(r"\\server\other\alice.bam")
    assert not scope.allows(r"\\host\dna\alice.bam")


def test_2654_unconfigured_unc_paths_stay_refused_without_probing() -> None:
    flavour = _RecordingFlavour()
    scope = FolderScope([r"C:\data"], pathmod=flavour)
    assert flavour.opened == [r"C:\data"]
    for refused in (
        r"\\server\share\genomes\a.bam",
        "//server/share/genomes/a.bam",
        r"\\.\PhysicalDrive0",
        r"\\?\GLOBALROOT\Device\Harddisk0",
    ):
        assert scope.refusal(refused) == "outside"
    assert flavour.opened == [r"C:\data"]


def test_2654_disallowed_roots_are_ignored_without_probing() -> None:
    flavour = _RecordingFlavour()
    scope = FolderScope(
        [
            r"\\.\PhysicalDrive0",
            r"\\?\GLOBALROOT\Device\Harddisk0",
            r"\\?\UNC\server\share\genomes",
            r"\??\UNC\server\share",
            r"\\server",
            r"\\server\\",
        ],
        pathmod=flavour,
    )
    assert scope.roots == ()
    assert flavour.opened == []
    assert not scope.allows(r"\\server\share\a.bam")
    assert not scope.allows(r"\\.\PhysicalDrive0")


def test_2654_path_in_root_does_not_match_drive_relative_to_drive_root() -> None:
    flavour = _RecordingFlavour()
    assert not path_in_root("C:", r"C:\\", pathmod=flavour)
    assert path_in_root(r"C:\data\a.bam", r"C:\\", pathmod=flavour)
    assert path_in_root(r"\\server\share", r"\\server\share\\", pathmod=flavour)


def test_2654_serve_explicit_roots_admits_unc_share_and_refuses_device_or_server_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from wgsextract_cli.commands import serve as serve_cmd
    from wgsextract_cli.core.config import settings
    from wgsextract_cli.core.utils import UsageError

    probed: list[str] = []

    def fake_is_dir(self: Path) -> bool:
        probed.append(str(self))
        return True

    monkeypatch.setattr(Path, "is_dir", fake_is_dir)
    monkeypatch.setitem(settings, "server_allowed_paths", [])

    for bad in (
        r"\\.\PhysicalDrive0",
        r"\\?\GLOBALROOT\Device\Harddisk0",
        r"\\?\UNC\server\share\genomes",
        r"\\server",
    ):
        with pytest.raises(UsageError, match="device or server-only"):
            serve_cmd._explicit_roots([bad])
    assert probed == []

    roots = serve_cmd._explicit_roots([r"\\server\share\genomes"])
    assert roots == [Path(r"\\server\share\genomes")]
    assert probed == [r"\\server\share\genomes"]


def test_2654_folder_scope_admits_intra_root_symlinks_and_refuses_escapes_loops_broken(
    tmp_path: Path,
) -> None:
    from wgsextract_cli.server.path_guard import PathGuard, RequestError

    root = tmp_path / "root"
    real_dir = root / "real"
    real_dir.mkdir(parents=True)
    real_file = real_dir / "v2.bam"
    real_file.write_bytes(b"synthetic")

    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.bam"
    secret.write_bytes(b"secret")

    intra_file = root / "latest.bam"
    intra_dir = root / "alias"
    escape_file = root / "escape.bam"
    escape_dir = root / "escape_dir"
    broken_inside = root / "broken.bam"
    broken_outside = root / "broken_outside.bam"
    loop_a = root / "loop_a"
    loop_b = root / "loop_b"
    try:
        intra_file.symlink_to(real_file)
        intra_dir.symlink_to(real_dir, target_is_directory=True)
        escape_file.symlink_to(secret)
        escape_dir.symlink_to(outside, target_is_directory=True)
        broken_inside.symlink_to(root / "missing.bam")
        broken_outside.symlink_to(outside / "missing.bam")
        loop_a.symlink_to(loop_b)
        loop_b.symlink_to(loop_a)
    except OSError:
        pytest.skip("Symlinks are unavailable")

    scope = FolderScope([root])
    guard = PathGuard([root])

    # Nonexistent regular output paths and intra-root symlinks are admitted
    # across both POSIX dir_fd and Windows readlink hop authorization.
    assert scope.allows(root / "future_output.bam")
    assert scope.allows(intra_file)
    assert scope.allows(intra_dir)
    assert scope.allows(intra_dir / "v2.bam")
    assert scope.allows(intra_dir / "future_output.bam")

    # Escaping, broken, and looping symlinks are strictly refused.
    for bad in (
        escape_file,
        escape_dir,
        escape_dir / "secret.bam",
        broken_inside,
        broken_outside,
        loop_a,
        loop_a / "child.bam",
    ):
        assert scope.refusal(bad) == "outside", bad
        assert not scope.allows(bad), bad

    # Destructive output writes still refuse overwriting even an intra-root symlink.
    with pytest.raises(RequestError) as refused:
        guard.check_output_path("output", intra_file)
    assert (refused.value.status, refused.value.code) == (403, "path_not_allowed")
    assert os.path.islink(intra_file)


def test_2654_path_in_root_folds_authority_without_folding_case_distinct_siblings() -> (
    None
):
    assert path_in_root(
        r"\\SERVER\SHARE\Data\sample.bam", r"\\server\share\Data", pathmod=ntpath
    )
    assert not path_in_root(
        r"\\SERVER\SHARE\data\sample.bam", r"\\server\share\Data", pathmod=ntpath
    )
    assert path_in_root(r"c:\case\Data\sample.bam", r"C:\case\Data", pathmod=ntpath)
    assert not path_in_root(r"C:\case\data\sample.bam", r"C:\case\Data", pathmod=ntpath)


def test_2654_authorize_link_hop_blocks_foreign_unc_and_case_distinct_siblings() -> (
    None
):
    unc_root = r"\\server\share\Data"
    assert authorize_link_hop(
        r"\\SERVER\SHARE\Data\sub\v2.bam", unc_root, (), pathmod=ntpath
    ) == ("sub", "v2.bam")
    assert authorize_link_hop(r"sub\v2.bam", unc_root, ("a",), pathmod=ntpath) == (
        "a",
        "sub",
        "v2.bam",
    )
    for bad in (
        r"\\host\share\Data\v2.bam",
        r"\\server\other\Data\v2.bam",
        r"\\server\share\data\v2.bam",
        r"..\data\v2.bam",
        r"\\.\PhysicalDrive0",
        r"\\?\UNC\server\share\Data\v2.bam",
        r"C:\local\v2.bam",
    ):
        assert authorize_link_hop(bad, unc_root, (), pathmod=ntpath) is None, bad

    # Local root refuses every UNC/network symlink target lexically.
    assert authorize_link_hop(r"\\host\share\x.bam", "/tmp/root", ("sub",)) is None
    assert authorize_link_hop("//host/share/x.bam", "/tmp/root", ("sub",)) is None


def test_2654_folder_scope_never_probes_unconfigured_unc_link_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    secret = outside / "secret.bam"
    secret.write_bytes(b"secret")

    evil_unc = root / "evil_unc.bam"
    evil_chain = root / "chain.bam"
    evil_outside = root / "escape.bam"
    try:
        evil_unc.symlink_to(r"\\host\share\secret.bam")
        evil_chain.symlink_to(evil_unc)
        evil_outside.symlink_to(secret)
    except OSError:
        pytest.skip("Symlinks are unavailable")

    scope = FolderScope([root])
    probed: list[str] = []
    real_realpath = os.path.realpath
    real_stat = os.stat
    real_lstat = os.lstat
    real_open = os.open

    def spy_realpath(
        path: os.PathLike[str] | str, *args: object, **kwargs: object
    ) -> str:
        probed.append(f"realpath:{os.fspath(path)}")
        return real_realpath(path, *args, **kwargs)  # type: ignore[arg-type]

    def spy_stat(
        path: os.PathLike[str] | str, *args: object, **kwargs: object
    ) -> os.stat_result:
        text = os.fspath(path) if isinstance(path, (str, os.PathLike)) else str(path)
        if r"\\host\share" in text or str(outside) in text:
            probed.append(f"stat:{text}")
        return real_stat(path, *args, **kwargs)  # type: ignore[arg-type]

    def spy_lstat(
        path: os.PathLike[str] | str, *args: object, **kwargs: object
    ) -> os.stat_result:
        text = os.fspath(path)
        if r"\\host\share" in text or str(outside) in text:
            probed.append(f"lstat:{text}")
        return real_lstat(path, *args, **kwargs)  # type: ignore[arg-type]

    def spy_open(path: os.PathLike[str] | str, *args: object, **kwargs: object) -> int:
        text = os.fspath(path)
        if r"\\host\share" in text or str(outside) in text:
            probed.append(f"open:{text}")
        return real_open(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os.path, "realpath", spy_realpath)
    monkeypatch.setattr(os, "stat", spy_stat)
    monkeypatch.setattr(os, "lstat", spy_lstat)
    monkeypatch.setattr(os, "open", spy_open)
    monkeypatch.setattr(
        os, "supports_dir_fd", {*os.supports_dir_fd, spy_stat, spy_open}
    )

    for link in (evil_unc, evil_chain, evil_outside):
        assert scope.refusal(link) == "outside"
        assert not scope.allows(link)
    assert probed == []


def test_2654_folder_scope_fails_closed_when_approved_root_is_replaced_with_symlink(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (outside / "secret.bam").write_bytes(b"secret")

    scope = FolderScope([root])
    root.rmdir()
    try:
        root.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Symlinks are unavailable")

    assert scope.refusal(root / "secret.bam") == "outside"
    assert not scope.allows(root / "secret.bam")


def test_2654_configured_mygenomes_root_refuses_unc_write_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from wgsextract_cli.commands import serve as serve_cmd

    monkeypatch.setattr(
        serve_cmd, "mygenomes_library", lambda: r"\\server\share\mygenomes"
    )
    assert serve_cmd._configured_mygenomes_root() is None


def test_2654_readlink_fallback_handles_intra_root_links_and_cloud_zero_reparse_tag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise the Windows/fallback branch directly: intra-root and cross-root
    symlinks work without probing unconfigured UNC targets, and verified zero-tag
    Windows cloud placeholders stay admitted while unverified ones fail closed."""
    monkeypatch.setattr(folder_scope, "supports_safe_dir_fd_links", lambda: False)

    root = tmp_path / "root"
    real_dir = root / "real"
    real_dir.mkdir(parents=True)
    real_file = real_dir / "v2.bam"
    real_file.write_bytes(b"synthetic")

    outside = tmp_path / "outside"
    outside.mkdir()
    outside_fa = outside / "hg38.fa"
    outside_fa.write_text(">chr1\nA\n", encoding="utf-8")

    intra_file = root / "latest.bam"
    intra_dir = root / "alias"
    cross_file = root / "hg38.fa"
    evil_unc = root / "evil_unc.bam"
    broken_inside = root / "broken.bam"
    loop_a = root / "loop_a"
    loop_b = root / "loop_b"
    try:
        intra_file.symlink_to(real_file)
        intra_dir.symlink_to(real_dir, target_is_directory=True)
        cross_file.symlink_to(outside_fa)
        evil_unc.symlink_to(r"\\host\share\secret.bam")
        broken_inside.symlink_to(root / "missing.bam")
        loop_a.symlink_to(loop_b)
        loop_b.symlink_to(loop_a)
    except OSError:
        pytest.skip("Symlinks are unavailable")

    scope = FolderScope([root])
    assert scope.allows(intra_file)
    assert scope.allows(intra_dir)
    assert scope.allows(intra_dir / "v2.bam")
    assert scope.allows(intra_dir / "future_output.bam")
    assert not scope.allows(cross_file)
    assert not scope.allows(evil_unc)
    assert not scope.allows(broken_inside)
    assert not scope.allows(loop_a)

    # Cross-allowed-root symlink to an explicitly allowed single-file root is admitted.
    two_roots = FolderScope([root, outside_fa])
    assert two_roots.allows(cross_file)

    # Verified zero-tag cloud reparse point stays admitted; unverified fails closed.
    cloud_bam = root / "hydrated.bam"
    unknown_bam = root / "unknown.bam"
    cloud_bam.write_bytes(b"bam")
    unknown_bam.write_bytes(b"bam")
    reparse_attr = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    monkeypatch.setattr(
        stat, "FILE_ATTRIBUTE_REPARSE_POINT", reparse_attr, raising=False
    )
    cloud_tag = 0x9000001A
    real_lstat = Path.lstat
    real_scandir = os.scandir

    def fake_stat_obj(info: os.stat_result, *, attrs: int, tag: int) -> SimpleNamespace:
        return SimpleNamespace(
            st_mode=info.st_mode,
            st_ino=info.st_ino,
            st_dev=info.st_dev,
            st_size=info.st_size,
            st_file_attributes=attrs,
            st_reparse_tag=tag,
        )

    def zero_tag_lstat(self: Path) -> object:
        info = real_lstat(self)
        if self in {cloud_bam, unknown_bam}:
            return fake_stat_obj(info, attrs=reparse_attr, tag=0)
        return info

    class _FakeEntry:
        def __init__(self, inner: os.DirEntry[str]) -> None:
            self._inner = inner
            self.name = inner.name

        def stat(self, *, follow_symlinks: bool = True) -> object:
            info = self._inner.stat(follow_symlinks=follow_symlinks)
            if self.name == cloud_bam.name:
                return fake_stat_obj(info, attrs=reparse_attr, tag=cloud_tag)
            if self.name == unknown_bam.name:
                return fake_stat_obj(info, attrs=reparse_attr, tag=0)
            return info

    class _FakeScandir:
        def __init__(self, path: os.PathLike[str] | str | int) -> None:
            self._inner = real_scandir(path)

        def __enter__(self) -> list[_FakeEntry]:
            return [_FakeEntry(item) for item in self._inner.__enter__()]

        def __exit__(self, *exc_info: object) -> object:
            return self._inner.__exit__(*exc_info)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "lstat", zero_tag_lstat)
        patch.setattr(os, "scandir", _FakeScandir)
        assert scope.allows(cloud_bam)
        assert not scope.allows(unknown_bam)


def test_2654_normalize_windows_readlink_target_strips_extended_prefixes() -> None:
    """Windows ``os.readlink`` ``\\\\?\\`` drive and UNC prefixes normalize cleanly while keeping device paths blocked."""
    from wgsextract_cli.core.folder_scope import (
        authorize_link_hop,
        is_device_path,
        normalize_windows_readlink_target,
    )

    assert (
        normalize_windows_readlink_target(r"\\?\D:\a\work\Grace\Grace.jpg")
        == r"D:\a\work\Grace\Grace.jpg"
    )
    assert (
        normalize_windows_readlink_target(r"\\?\UNC\server\share\sample.cram")
        == r"\\server\share\sample.cram"
    )
    assert authorize_link_hop(
        normalize_windows_readlink_target(r"\\?\D:\a\work\Grace\Grace.jpg"),
        r"D:\a\work",
        ("Ada",),
        pathmod=ntpath,
    ) == ("Grace", "Grace.jpg")
    for device in (
        r"\\.\PhysicalDrive0",
        r"\\?\Volume{01234567-89ab-cdef-0123-456789abcdef}\a",
        r"\\?\GLOBALROOT\Device\HarddiskVolume1\a",
        r"\\?\PIPE\wgse",
    ):
        assert normalize_windows_readlink_target(device) == device
        assert is_device_path(normalize_windows_readlink_target(device))

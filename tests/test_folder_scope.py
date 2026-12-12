"""Unit tests for FolderScope UNC share containment and intra-root symlink safety (#2654)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.server_path_cases import _RecordingFlavour
from wgsextract_cli.commands import serve as serve_cmd
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.folder_scope import (
    FolderScope,
    is_device_path,
    is_disallowed_root_path,
    is_network_path,
    is_unc_share_path,
    path_in_root,
)
from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.server.operations import PathGuard, RequestError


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

    # Paths strictly inside the configured UNC root are admitted.
    for allowed in (
        r"\\server\share\genomes",
        r"\\server\share\genomes\sample.bam",
        r"\\SERVER\SHARE\Genomes\nested\a.cram",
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

    # Intra-root symlinks and nonexistent regular output paths are admitted for read scope.
    assert scope.allows(intra_file)
    assert scope.allows(intra_dir)
    assert scope.allows(intra_dir / "v2.bam")
    assert scope.allows(root / "future_output.bam")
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

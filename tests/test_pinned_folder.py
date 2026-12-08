"""Staged files open without following links or hard links (#2364, #2416)."""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path

import pytest

from wgsextract_cli.core import pinned_folder, read_scope, windows_no_reparse
from wgsextract_cli.core.atomic_output import publish_output_set
from wgsextract_cli.core.pinned_folder import StagedPathError, open_staged

WRITE = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
FOLDER_RELATIVE = os.open in os.supports_dir_fd
WINDOWS = sys.platform == "win32"


def _open_by_path(monkeypatch):
    """Open as on a Windows network drive: by path, then check the opened file."""
    monkeypatch.setattr(os, "supports_dir_fd", set())
    if WINDOWS:
        monkeypatch.setattr(windows_no_reparse, "on_local_drive", lambda path: False)


@pytest.fixture(params=["by folder descriptor", "no-reparse walk", "by path"])
def opener(request, monkeypatch):
    """Every way of opening: POSIX folder descriptors, the Windows no-reparse
    walk and the Windows path checks."""
    if request.param == "by folder descriptor" and not FOLDER_RELATIVE:
        pytest.skip("needs folder-relative opens")
    if request.param == "no-reparse walk" and not WINDOWS:
        pytest.skip("needs a local Windows drive")
    if request.param == "by path":
        _open_by_path(monkeypatch)
    return request.param


def _symlink_or_skip(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError:
        pytest.skip("symlinks are unavailable")


def _link_folder(link: Path, target: Path, kind: str) -> None:
    if kind == "junction":
        from _winapi import CreateJunction

        CreateJunction(str(target), str(link))
    else:
        _symlink_or_skip(link, target)


def test_2364_writes_and_truncates_a_plain_partial(tmp_path, opener):
    partial = tmp_path / "big.bin.partial"
    partial.write_bytes(b"old bytes")

    with open_staged(partial, WRITE, "wb", label="partial") as f:
        f.write(b"new")

    assert partial.read_bytes() == b"new"


@pytest.mark.parametrize("exists", [True, False], ids=["existing", "dangling"])
def test_2364_never_writes_through_a_symlinked_partial(
    tmp_path, tmp_path_factory, opener, exists
):
    outside = tmp_path_factory.mktemp("outside") / "external.bin"
    if exists:
        outside.write_bytes(b"external data")
    partial = tmp_path / "big.bin.partial"
    _symlink_or_skip(partial, outside)

    with pytest.raises(StagedPathError, match="symbolic link"):
        open_staged(partial, WRITE, "wb", label="partial")

    if exists:
        assert outside.read_bytes() == b"external data"
    else:
        assert not outside.exists()


def test_2364_never_writes_or_truncates_a_hard_linked_partial(
    tmp_path, tmp_path_factory, opener
):
    outside = tmp_path_factory.mktemp("outside") / "external.bin"
    outside.write_bytes(b"external data")
    partial = tmp_path / "big.bin.partial"
    try:
        os.link(outside, partial)
    except OSError:
        pytest.skip("hard links are unavailable")

    with pytest.raises(StagedPathError, match="hard link"):
        open_staged(partial, WRITE, "wb", label="partial")
    with open_staged(partial, os.O_RDONLY, "rb", label="partial") as f:
        assert f.read() == b"external data"

    assert outside.read_bytes() == b"external data"


def test_2364_refuses_a_partial_whose_folder_links_out_of_scope(
    tmp_path, tmp_path_factory
):
    library = tmp_path / "library"
    library.mkdir()
    outside = tmp_path_factory.mktemp("outside")
    _symlink_or_skip(library / "references", outside)
    partial = library / "references" / "big.bin.partial"

    with (
        read_scope.limited_to_folders([library]),
        pytest.raises(StagedPathError, match="outside the allowed folders"),
    ):
        open_staged(partial, WRITE, "wb", label="partial")

    assert not list(outside.iterdir())


def test_2364_follows_a_linked_folder_where_the_scope_allows_it(tmp_path):
    library = tmp_path / "library"
    library.mkdir()
    linked = tmp_path / "linked library"
    _symlink_or_skip(linked, library)

    for scope in ([linked], [library]):
        with (
            read_scope.limited_to_folders(scope),
            open_staged(linked / "big.bin.partial", WRITE, "wb", label="p") as f,
        ):
            f.write(b"bytes")

    assert (library / "big.bin.partial").read_bytes() == b"bytes"


@pytest.mark.skipif(
    not (FOLDER_RELATIVE or WINDOWS), reason="needs folder-relative opens"
)
@pytest.mark.parametrize(
    "kind",
    [
        "symlink",
        pytest.param(
            "junction",
            marks=pytest.mark.skipif(not WINDOWS, reason="needs Windows junctions"),
        ),
    ],
)
def test_2364_refuses_a_partial_folder_swapped_after_the_scope_check(
    tmp_path, tmp_path_factory, monkeypatch, kind
):
    ancestor = tmp_path / "library" / "references"
    partial = ancestor / "genome" / "big.bin.partial"
    partial.parent.mkdir(parents=True)
    outside = tmp_path_factory.mktemp("outside")
    (outside / "genome").mkdir()
    may_follow = read_scope.may_follow

    def swap_after_check(path):
        allowed = may_follow(path)
        ancestor.rename(tmp_path / "moved")
        _link_folder(ancestor, outside, kind)
        return allowed

    monkeypatch.setattr(read_scope, "may_follow", swap_after_check)
    with pytest.raises(StagedPathError, match="symbolic link"):
        open_staged(partial, WRITE, "wb", label="partial")

    assert not list((outside / "genome").iterdir())


def test_2364_pinned_folder_keeps_writing_where_it_was_opened(
    tmp_path, tmp_path_factory, opener
):
    state = tmp_path / "state"
    state.mkdir()
    with pinned_folder.pin_folder(state) as pinned:
        child = pinned.child("cache", create=True)
    with child:
        if opener == "by folder descriptor":
            # A swap after the folder was opened can't redirect the writes.
            (state / "cache").rename(tmp_path / "moved")
            _symlink_or_skip(state / "cache", tmp_path_factory.mktemp("outside"))
            written = tmp_path / "moved" / "thumb"
        else:
            written = state / "cache" / "thumb"
        os.close(child.open("thumb", os.O_WRONLY | os.O_CREAT | os.O_EXCL))
        assert child.names() == ["thumb"]
        os.close(child.open("thumb2", os.O_WRONLY | os.O_CREAT | os.O_EXCL))
        assert sorted(child.names()) == ["thumb", "thumb2"]

    assert written.is_file()


def test_2364_pinned_folder_refuses_a_linked_child(tmp_path, tmp_path_factory, opener):
    _symlink_or_skip(tmp_path / "cache", tmp_path_factory.mktemp("outside"))

    with (
        pinned_folder.pin_folder(tmp_path) as pinned,
        pytest.raises(StagedPathError, match="is a link"),
    ):
        pinned.child("cache", create=True)


def test_2364_by_path_open_refuses_a_file_swapped_after_the_link_check(
    tmp_path, tmp_path_factory, monkeypatch
):
    # As on a Windows network drive: no folder handles and no O_NOFOLLOW.
    _open_by_path(monkeypatch)
    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
    outside = tmp_path_factory.mktemp("outside") / "external.bin"
    outside.write_bytes(b"external data")
    partial = tmp_path / "big.bin.partial"
    partial.write_bytes(b"partial bytes")
    opened = Path(os.path.realpath(tmp_path), partial.name)
    os_open = os.open

    def swap_then_open(path, *args, **kwargs):
        # A local writer swaps the checked file for a link just before the open.
        if path == opened and not partial.is_symlink():
            partial.unlink()
            _symlink_or_skip(partial, outside)
        return os_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap_then_open)
    with (
        pinned_folder.pin_folder(tmp_path) as folder,
        pytest.raises(StagedPathError, match="changed when opened"),
    ):
        folder.open(partial.name, os.O_WRONLY)

    assert outside.read_bytes() == b"external data"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs FIFOs")
@pytest.mark.parametrize("flags", [WRITE, os.O_RDONLY], ids=["write", "read"])
def test_2364_refuses_a_fifo_partial_without_waiting_for_a_peer(tmp_path, flags):
    fifo = tmp_path / "big.bin.partial"
    os.mkfifo(fifo)
    refusals: list[OSError] = []

    def open_fifo():
        try:
            open_staged(fifo, flags, "wb" if flags else "rb", label="partial").close()
        except OSError as exc:
            refusals.append(exc)

    opener = threading.Thread(target=open_fifo, daemon=True)
    opener.start()
    opener.join(timeout=10)
    waited = opener.is_alive()
    if waited:
        # Give the blocked open its peer so the thread can end.
        peer = os.O_WRONLY if flags == os.O_RDONLY else os.O_RDONLY
        os.close(os.open(fifo, peer | os.O_NONBLOCK))
        opener.join(timeout=10)

    assert not waited
    assert len(refusals) == 1 and isinstance(refusals[0], StagedPathError)
    assert "not a regular file" in str(refusals[0])


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="needs O_PATH")
def test_2364_writes_a_partial_in_a_folder_without_read_permission(tmp_path):
    library = tmp_path / "library"
    library.mkdir()
    library.chmod(0o300)
    try:
        with open_staged(library / "big.bin.partial", WRITE, "wb", label="p") as f:
            f.write(b"bytes")
    finally:
        library.chmod(0o700)

    assert (library / "big.bin.partial").read_bytes() == b"bytes"


@pytest.mark.parametrize(
    ("final", "expected", "same"),
    [
        ("\\\\?\\C:\\Library\\big.bin.partial", "C:\\Library\\big.bin.partial", True),
        ("\\\\?\\C:\\Library\\big.bin.partial", "c:/library/BIG.bin.partial", True),
        ("C:\\Library\\big.bin.partial", "C:\\Library\\big.bin.partial", True),
        ("\\\\?\\UNC\\server\\share\\big.bin", "\\\\server\\share\\big.bin", True),
        ("\\\\?\\C:\\Outside\\big.bin.partial", "C:\\Library\\big.bin.partial", False),
        ("\\\\?\\UNC\\server\\share\\big.bin", "C:\\share\\big.bin", False),
        ("\\\\?\\UNC\\other\\share\\big.bin", "\\\\server\\share\\big.bin", False),
        ("\\\\?\\Volume{1234}\\big.bin", "C:\\big.bin", False),
        ("\\\\?\\C:\\Library\\big.bin", "\\\\?\\C:\\Library\\big.bin", True),
        ("C:\\Library\\big.bin", "\\\\?\\c:\\library\\BIG.bin", True),
        (
            "\\\\?\\UNC\\server\\share\\big.bin",
            "\\\\?\\UNC\\server\\share\\big.bin",
            True,
        ),
        ("\\\\server\\share\\big.bin", "\\\\?\\UNC\\server\\share\\big.bin", True),
        ("\\\\?\\C:\\Outside\\big.bin", "\\\\?\\C:\\Library\\big.bin", False),
        (
            "\\\\?\\UNC\\other\\share\\big.bin",
            "\\\\?\\UNC\\server\\share\\big.bin",
            False,
        ),
        ("\\\\?\\C:\\share\\big.bin", "\\\\?\\UNC\\server\\share\\big.bin", False),
    ],
    ids=[
        "drive",
        "case and separators",
        "no prefix",
        "UNC",
        "other folder",
        "UNC against drive",
        "other server",
        "volume GUID",
        "prefixed drive expected",
        "prefixed expected only",
        "prefixed UNC expected",
        "plain final, prefixed UNC expected",
        "prefixed expected, other folder",
        "prefixed UNC expected, other server",
        "prefixed UNC expected against drive",
    ],
)
def test_2416_final_path_matches_only_the_same_windows_path(final, expected, same):
    assert pinned_folder._same_windows_path(final, expected) is same


@pytest.mark.skipif(not WINDOWS, reason="needs Windows junctions")
@pytest.mark.parametrize("mode", ["no-reparse walk", "by path"])
def test_2416_refuses_a_folder_swapped_for_a_junction_with_no_scope(
    tmp_path, tmp_path_factory, monkeypatch, mode
):
    # No read scope is set, as in a plain command-line run.
    if mode == "by path":
        _open_by_path(monkeypatch)
    library = tmp_path / "library"
    library.mkdir()
    partial = library / "big.bin.partial"
    outside = tmp_path_factory.mktemp("outside")
    (outside / partial.name).write_bytes(b"external data")
    may_follow = read_scope.may_follow

    def swap_after_check(path):
        allowed = may_follow(path)
        library.rename(tmp_path / "moved")
        _link_folder(library, outside, "junction")
        return allowed

    monkeypatch.setattr(read_scope, "may_follow", swap_after_check)
    with pytest.raises(StagedPathError):
        open_staged(partial, WRITE, "wb", label="partial")

    assert (outside / partial.name).read_bytes() == b"external data"
    if mode == "no-reparse walk":
        assert sorted(p.name for p in outside.iterdir()) == [partial.name]


@pytest.mark.skipif(not WINDOWS, reason="needs Windows junctions")
def test_2416_final_path_check_refuses_a_file_opened_through_a_junction(
    tmp_path, tmp_path_factory
):
    outside = tmp_path_factory.mktemp("outside")
    (outside / "big.bin.partial").write_bytes(b"external data")
    junction = tmp_path / "library"
    _link_folder(junction, outside, "junction")
    fd = os.open(junction / "big.bin.partial", os.O_RDONLY)
    try:
        with pytest.raises(StagedPathError, match="changed when opened"):
            pinned_folder._require_final_path(fd, junction / "big.bin.partial")
        real = Path(os.path.realpath(outside), "big.bin.partial")
        pinned_folder._require_final_path(fd, real)
    finally:
        os.close(fd)


@pytest.mark.skipif(not WINDOWS, reason="needs a local Windows drive")
def test_2416_no_reparse_open_refuses_a_symlinked_name(tmp_path, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside") / "thumb"
    outside.write_bytes(b"external data")
    _symlink_or_skip(tmp_path / "thumb", outside)

    with (
        pinned_folder.pin_folder(tmp_path) as folder,
        pytest.raises(StagedPathError, match="symbolic link"),
    ):
        # Opened directly, past open_staged's check of the name.
        folder.open("thumb", WRITE)

    assert outside.read_bytes() == b"external data"


@pytest.mark.skipif(not WINDOWS, reason="needs a local Windows drive")
def test_2416_held_folders_cannot_be_renamed_while_pinned(tmp_path):
    cache = tmp_path / "state" / "cache"
    cache.mkdir(parents=True)

    with pinned_folder.pin_folder(cache) as folder:
        for held in (cache, cache.parent):
            with pytest.raises(PermissionError):
                held.rename(tmp_path / "moved")
        os.close(folder.open("thumb", os.O_WRONLY | os.O_CREAT | os.O_EXCL))
        folder.replace("thumb", "renamed")
        assert folder.names() == ["renamed"]
        folder.unlink("renamed")

    cache.rename(tmp_path / "moved")


def _swap_in(partial: Path, data: bytes) -> None:
    other = partial.with_name("other")
    other.write_bytes(data)
    other.replace(partial)


def test_2424_require_held_has_the_rollback_move_back_a_file_its_rename_moved(
    tmp_path,
):
    partial = tmp_path / "big.bin.partial"
    dest = tmp_path / "big.bin"
    partial.write_bytes(b"hashed bytes")
    dest.write_bytes(b"previous")

    with open_staged(partial, os.O_RDONLY, "rb", label="partial") as staged:
        require_published = pinned_folder.require_held(
            staged, partial, dest, label="partial"
        )
        # Another file takes the name between the check and the rename.
        _swap_in(partial, b"other bytes!")
        with pytest.raises(StagedPathError, match="changed while it was published$"):
            publish_output_set(
                {partial: dest},
                finalize=require_published,
                retain_staged_on_error=True,
            )

    assert dest.read_bytes() == b"previous"
    assert partial.read_bytes() == b"other bytes!"


def _moved_while_the_name_is_taken_again(partial: Path, dest: Path):
    """The check after a rename that moved another file to ``dest``, with a
    third file at ``partial`` since."""
    partial.write_bytes(b"hashed bytes")
    with open_staged(partial, os.O_RDONLY, "rb", label="partial") as staged:
        require_published = pinned_folder.require_held(
            staged, partial, dest, label="partial"
        )
        _swap_in(partial, b"other bytes!")
        partial.replace(dest)
        _swap_in(partial, b"third file")
        return require_published


def test_2424_require_held_removes_the_moved_file_if_the_name_is_taken_again(
    tmp_path,
):
    partial = tmp_path / "big.bin.partial"
    dest = tmp_path / "big.bin"
    require_published = _moved_while_the_name_is_taken_again(partial, dest)

    with pytest.raises(StagedPathError, match="it was removed from"):
        require_published()

    assert not dest.exists()
    assert partial.read_bytes() == b"third file"


def test_2424_require_held_says_when_the_moved_file_stays_at_dest(
    tmp_path, monkeypatch
):
    partial = tmp_path / "big.bin.partial"
    dest = tmp_path / "big.bin"
    require_published = _moved_while_the_name_is_taken_again(partial, dest)

    def sharing_violation(path, *args, **kwargs):
        raise PermissionError(13, "in use", str(path))

    monkeypatch.setattr(os, "unlink", sharing_violation)
    with pytest.raises(StagedPathError, match="it was left at") as refused:
        require_published()

    assert isinstance(refused.value.__cause__, PermissionError)
    assert dest.read_bytes() == b"other bytes!"

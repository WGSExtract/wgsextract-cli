"""Staged files open without following links or hard links (#2364)."""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path

import pytest

from wgsextract_cli.core import pinned_folder, read_scope
from wgsextract_cli.core.pinned_folder import StagedPathError, open_staged

WRITE = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
FOLDER_RELATIVE = os.open in os.supports_dir_fd


@pytest.fixture(params=["by folder descriptor", "by path"])
def opener(request, monkeypatch):
    """Both ways of opening: POSIX folder descriptors and the Windows path checks."""
    if request.param == "by folder descriptor" and not FOLDER_RELATIVE:
        pytest.skip("needs folder-relative opens")
    if request.param == "by path":
        monkeypatch.setattr(os, "supports_dir_fd", set())
    return request.param


def _symlink_or_skip(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError:
        pytest.skip("symlinks are unavailable")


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


@pytest.mark.skipif(not FOLDER_RELATIVE, reason="needs folder-relative opens")
def test_2364_refuses_a_partial_folder_swapped_after_the_scope_check(
    tmp_path, tmp_path_factory, monkeypatch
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
        _symlink_or_skip(ancestor, outside)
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
    # As on Windows: no folder descriptors and no O_NOFOLLOW at the open.
    monkeypatch.setattr(os, "supports_dir_fd", set())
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

"""Regressions for #2252: confirmed output deletion quarantines before it deletes."""

from __future__ import annotations

import ctypes
import errno
import logging
import os
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from wgsextract_cli.server import _private_folder_macos, library_output_quarantine
from wgsextract_cli.server.library import _id, file_stamp
from wgsextract_cli.server.library_browse import _directory
from wgsextract_cli.server.library_output_quarantine import QUARANTINE_FOLDER
from wgsextract_cli.server.library_outputs import (
    delete_verified_outputs,
    unlink_verified_file,
    verify_regular_file_in_root,
)
from wgsextract_cli.server.operations import PathGuard, RequestError
from wgsextract_cli.server.transport import LibraryFile


def _make_file(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _leave_in_quarantine(root: Path, folder: Path, name: str, data: bytes) -> Path:
    """Leave ``name`` in a slot, as a deletion interrupted after its move would.

    The slot comes from ``quarantine_slot``, so its owner and permissions are
    the ones a real deletion gives it on each platform.
    """
    parts = folder.relative_to(root).parts
    with (
        _directory(root, parts, pin=False) as parent,
        library_output_quarantine.quarantine_slot(parent, root, parts) as slot,
    ):
        left = slot.path / name
        left.write_bytes(data)
    return left


def _swap(path: Path, data: bytes) -> None:
    """Replace ``path`` with a different file (a new inode) in one rename."""
    staged = path.with_name(path.name + ".swap")
    staged.write_bytes(data)
    os.replace(staged, path)


def _before_first_rename(
    monkeypatch: pytest.MonkeyPatch,
    before: Callable[[], object],
    after: Callable[[], object] = lambda: None,
) -> None:
    """Run ``before`` and ``after`` around the move of the file into quarantine."""
    real_rename = os.rename
    calls = 0

    def rename(*args: Any, **kwargs: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            before()
        real_rename(*args, **kwargs)
        if calls == 1:
            after()

    monkeypatch.setattr(os, "rename", rename)


def _hold_slot_like_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hold the slot inside ``_directory``, as the Windows branch does.

    ``_directory`` turns any OSError crossing it into a 403 or 404, so the
    deletion must map its own errors before they leave the slot.
    """
    real_slot = library_output_quarantine.quarantine_slot

    @contextmanager
    def slot(
        parent: int | Path, root: Path, folder: tuple[str, ...]
    ) -> Iterator[library_output_quarantine.QuarantineSlot]:
        with (
            _directory(root, folder, pin=False),
            real_slot(parent, root, folder) as held,
        ):
            yield held

    monkeypatch.setattr(library_output_quarantine, "quarantine_slot", slot)


def _delete(path: Path, guard: PathGuard) -> None:
    verified = verify_regular_file_in_root(path, guard)
    unlink_verified_file(verified, guard, expected_stamp=file_stamp(verified.info))


def test_2252_normal_deletion_removes_file_and_leaves_no_quarantine(
    tmp_path: Path,
) -> None:
    root = tmp_path / "genomes"
    output = _make_file(root / "Ann" / "wgse" / "calls.vcf.gz", b"generated")
    guard = PathGuard([root], allow_destructive=True)

    _delete(output, guard)

    assert not output.exists()
    assert not (output.parent / QUARANTINE_FOLDER).exists()


def test_2252_file_swapped_before_unlink_is_restored_not_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "genomes"
    output = _make_file(root / "Ann" / "wgse" / "calls.vcf.gz", b"generated")
    guard = PathGuard([root], allow_destructive=True)
    verified = verify_regular_file_in_root(output, guard)
    _before_first_rename(monkeypatch, lambda: _swap(output, b"generated"))

    with pytest.raises(RequestError) as error:
        unlink_verified_file(verified, guard, expected_stamp=file_stamp(verified.info))

    assert (error.value.status, error.value.code) == (409, "library_changed")
    assert output.read_bytes() == b"generated"
    assert output.stat().st_ino != verified.info.st_ino
    assert not (output.parent / QUARANTINE_FOLDER).exists()


def test_2252_restore_never_overwrites_a_new_file_at_the_original_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "genomes"
    output = _make_file(root / "Ann" / "wgse" / "calls.vcf.gz", b"generated")
    guard = PathGuard([root], allow_destructive=True)
    verified = verify_regular_file_in_root(output, guard)
    _before_first_rename(
        monkeypatch,
        lambda: _swap(output, b"swapped-in"),
        lambda: output.write_bytes(b"newcomer"),
    )

    with pytest.raises(RequestError) as error:
        unlink_verified_file(verified, guard, expected_stamp=file_stamp(verified.info))

    assert (error.value.status, error.value.code) == (500, "delete_restore_failed")
    assert output.read_bytes() == b"newcomer"
    [kept] = (output.parent / QUARANTINE_FOLDER).glob("*/calls.vcf.gz")
    assert kept.read_bytes() == b"swapped-in"
    assert str(kept) in str(error.value)


@pytest.mark.parametrize("held_like_windows", [False, True])
def test_2252_failed_delete_after_match_restores_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held_like_windows: bool
) -> None:
    root = tmp_path / "genomes"
    output = _make_file(root / "Ann" / "wgse" / "calls.vcf.gz", b"generated")
    guard = PathGuard([root], allow_destructive=True)
    if held_like_windows:
        _hold_slot_like_windows(monkeypatch)
    real_unlink = os.unlink
    calls = 0

    def unlink(*args: Any, **kwargs: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise PermissionError(errno.EACCES, "denied")
        real_unlink(*args, **kwargs)

    monkeypatch.setattr(os, "unlink", unlink)

    with pytest.raises(RequestError) as error:
        _delete(output, guard)

    assert (error.value.status, error.value.code) == (500, "delete_failed")
    assert output.read_bytes() == b"generated"
    assert not (output.parent / QUARANTINE_FOLDER).exists()


@pytest.mark.parametrize("held_like_windows", [False, True])
def test_2252_output_gone_before_quarantine_is_library_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held_like_windows: bool
) -> None:
    root = tmp_path / "genomes"
    output = _make_file(root / "Ann" / "wgse" / "calls.vcf.gz", b"generated")
    guard = PathGuard([root], allow_destructive=True)
    if held_like_windows:
        _hold_slot_like_windows(monkeypatch)
    _before_first_rename(monkeypatch, output.unlink)

    with pytest.raises(RequestError) as error:
        _delete(output, guard)

    assert (error.value.status, error.value.code) == (409, "library_changed")
    assert not (output.parent / QUARANTINE_FOLDER).exists()


def _fail_slot_creation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Refuse to create any folder inside the quarantine folder."""

    def fail_inside_quarantine(make: Callable[..., None]) -> Callable[..., None]:
        def create(path: Any, *args: Any, **kwargs: Any) -> None:
            if Path(path).name != QUARANTINE_FOLDER:
                raise PermissionError(errno.EACCES, "denied")
            make(path, *args, **kwargs)

        return create

    if sys.platform == "win32":
        monkeypatch.setattr(
            library_output_quarantine,
            "create_owner_only_folder",
            fail_inside_quarantine(library_output_quarantine.create_owner_only_folder),
        )
    else:
        monkeypatch.setattr(os, "mkdir", fail_inside_quarantine(os.mkdir))


def test_2252_slot_that_cannot_be_created_is_a_refusal_not_a_denial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "genomes"
    output = _make_file(root / "Ann" / "wgse" / "calls.vcf.gz", b"generated")
    guard = PathGuard([root], allow_destructive=True)
    _hold_slot_like_windows(monkeypatch)
    _fail_slot_creation(monkeypatch)

    with pytest.raises(RequestError) as error:
        _delete(output, guard)

    assert (error.value.status, error.value.code) == (500, "delete_failed")
    assert str(output.parent / QUARANTINE_FOLDER) in str(error.value)
    assert output.read_bytes() == b"generated"
    assert not (output.parent / QUARANTINE_FOLDER).exists()


def test_2252_swapped_output_keeps_its_unreviewed_sidecar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "genomes"
    output = _make_file(root / "Ann" / "wgse" / "calls.vcf.gz", b"generated")
    index = _make_file(root / "Ann" / "wgse" / "calls.vcf.gz.tbi", b"index")
    guard = PathGuard([root], allow_destructive=True)
    file_id = _id(output)
    file = LibraryFile(
        id=file_id,
        name=output.name,
        kind="VCF",
        size_bytes=output.stat().st_size,
        status="ready",
        origin="generated",
    )
    stamps = {file_id: file_stamp(output.lstat())}
    _before_first_rename(monkeypatch, lambda: _swap(output, b"replacement"))

    with pytest.raises(RequestError) as error:
        delete_verified_outputs(
            [file_id], {file_id: file}, {file_id: output}, stamps, guard
        )

    assert error.value.code == "library_changed"
    assert output.read_bytes() == b"replacement"
    assert index.read_bytes() == b"index"


def test_2252_next_deletion_restores_files_left_by_an_interrupted_one(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "genomes"
    folder = root / "Ann" / "wgse"
    output = _make_file(folder / "calls.vcf.gz", b"generated")
    left = _leave_in_quarantine(root, folder, "left.bam", b"left-behind")
    taken = _leave_in_quarantine(root, folder, "taken.bam", b"left-behind-too")
    newer = _make_file(folder / "taken.bam", b"newer")
    guard = PathGuard([root], allow_destructive=True)

    with caplog.at_level(logging.WARNING):
        _delete(output, guard)

    assert not output.exists()
    assert (folder / "left.bam").read_bytes() == b"left-behind"
    assert not left.exists()
    assert newer.read_bytes() == b"newer"
    assert taken.read_bytes() == b"left-behind-too"
    assert str(taken) in caplog.text


def test_2252_recovery_skips_the_slot_of_a_deletion_still_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Two deleters share a folder, as two server processes can."""
    root = tmp_path / "genomes"
    folder = root / "Ann" / "wgse"
    first = _make_file(folder / "calls.vcf.gz", b"generated")
    second = _make_file(folder / "calls.bam", b"aligned")
    guard = PathGuard([root], allow_destructive=True)
    first_verified = verify_regular_file_in_root(first, guard)
    second_verified = verify_regular_file_in_root(second, guard)
    # The second deletion recovers the folder while the first holds its
    # file in quarantine, before checking and unlinking it there.
    _before_first_rename(
        monkeypatch,
        lambda: None,
        lambda: unlink_verified_file(
            second_verified, guard, expected_stamp=file_stamp(second_verified.info)
        ),
    )

    with caplog.at_level(logging.INFO):
        unlink_verified_file(
            first_verified, guard, expected_stamp=file_stamp(first_verified.info)
        )

    assert not first.exists()
    assert not second.exists()
    assert "another deletion is using it" in caplog.text
    assert "Restored" not in caplog.text
    assert not (folder / QUARANTINE_FOLDER).exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_2252_quarantine_folder_is_private_while_in_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "genomes"
    output = _make_file(root / "Ann" / "wgse" / "calls.vcf.gz", b"generated")
    quarantine = output.parent / QUARANTINE_FOLDER
    quarantine.mkdir()
    quarantine.chmod(0o755)
    guard = PathGuard([root], allow_destructive=True)
    modes: list[int] = []
    _before_first_rename(
        monkeypatch, lambda: modes.append(stat.S_IMODE(quarantine.stat().st_mode))
    )

    _delete(output, guard)

    assert modes == [0o700]
    assert not output.exists()


def _not_mine(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every file look owned by another user."""
    if sys.platform != "win32":
        uid = os.geteuid()
        monkeypatch.setattr(os, "geteuid", lambda: uid + 1)


def _world_writable(quarantine: Path) -> None:
    quarantine.chmod(0o777)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX owners and modes")
@pytest.mark.parametrize(
    ("make_untrusted", "reason"),
    [
        (lambda _quarantine, monkeypatch: _not_mine(monkeypatch), "another user"),
        (lambda quarantine, _monkeypatch: _world_writable(quarantine), "other users"),
    ],
    ids=["foreign", "writable"],
)
def test_2252_untrusted_quarantine_is_never_restored_from(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    make_untrusted: Callable[[Path, pytest.MonkeyPatch], None],
    reason: str,
) -> None:
    root = tmp_path / "genomes"
    folder = root / "Ann" / "wgse"
    output = _make_file(folder / "calls.vcf.gz", b"generated")
    quarantine = folder / QUARANTINE_FOLDER
    planted = _make_file(quarantine / "a" / "planted.bam", b"planted")
    (quarantine / "a").chmod(0o700)
    guard = PathGuard([root], allow_destructive=True)
    verified = verify_regular_file_in_root(output, guard)
    make_untrusted(quarantine, monkeypatch)

    with caplog.at_level(logging.WARNING), pytest.raises(RequestError) as error:
        unlink_verified_file(verified, guard, expected_stamp=file_stamp(verified.info))

    assert (error.value.status, error.value.code) == (500, "delete_failed")
    assert reason in str(error.value) and str(quarantine) in str(error.value)
    assert str(quarantine) in caplog.text
    assert not (folder / "planted.bam").exists()
    assert planted.read_bytes() == b"planted"
    assert output.read_bytes() == b"generated"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_2252_writable_slot_is_never_restored_from(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "genomes"
    folder = root / "Ann" / "wgse"
    output = _make_file(folder / "calls.vcf.gz", b"generated")
    planted = _leave_in_quarantine(root, folder, "planted.bam", b"planted")
    planted.parent.chmod(0o777)
    left = _leave_in_quarantine(root, folder, "left.bam", b"left-behind")
    guard = PathGuard([root], allow_destructive=True)

    with caplog.at_level(logging.WARNING):
        _delete(output, guard)

    assert not output.exists()
    assert not (folder / "planted.bam").exists()
    assert planted.read_bytes() == b"planted"
    assert f"Didn't restore anything from {planted.parent}" in caplog.text
    assert (folder / "left.bam").read_bytes() == b"left-behind"
    assert not left.exists()


_MACOS_ACL = pytest.mark.skipif(sys.platform != "darwin", reason="macOS extended ACLs")
_OTHERS_MAY_CHANGE = "everyone allow list,search,add_file,add_subdirectory,delete_child"


def _add_acl_entry(path: Path, entry: str) -> None:
    subprocess.run(["chmod", "+a", entry, str(path)], check=True)


def _acl_entries(path: Path) -> list[str]:
    """The ACL entries ``ls -led`` lists for ``path``, one per line."""
    listing = subprocess.run(
        ["ls", "-led", str(path)], check=True, capture_output=True, text=True
    ).stdout
    return listing.splitlines()[1:]


@_MACOS_ACL
def test_2374_quarantine_drops_acl_entries_inherited_from_the_output_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "genomes"
    output = _make_file(root / "Ann" / "wgse" / "calls.vcf.gz", b"generated")
    _add_acl_entry(
        output.parent, f"{_OTHERS_MAY_CHANGE},file_inherit,directory_inherit"
    )
    quarantine = output.parent / QUARANTINE_FOLDER
    seen: dict[str, list[str]] = {}

    def record() -> None:
        (slot,) = (path for path in quarantine.iterdir() if path.is_dir())
        seen.update(quarantine=_acl_entries(quarantine), slot=_acl_entries(slot))

    _before_first_rename(monkeypatch, record)

    _delete(output, PathGuard([root], allow_destructive=True))

    assert seen == {"quarantine": [], "slot": []}
    assert not output.exists()
    assert not quarantine.exists()


@_MACOS_ACL
def test_2374_acl_writable_quarantine_is_refused_and_never_restored_from(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "genomes"
    folder = root / "Ann" / "wgse"
    output = _make_file(folder / "calls.vcf.gz", b"generated")
    planted = _leave_in_quarantine(root, folder, "planted.bam", b"planted")
    quarantine = folder / QUARANTINE_FOLDER
    _add_acl_entry(quarantine, _OTHERS_MAY_CHANGE)
    guard = PathGuard([root], allow_destructive=True)

    with caplog.at_level(logging.WARNING), pytest.raises(RequestError) as error:
        _delete(output, guard)

    assert (error.value.status, error.value.code) == (500, "delete_failed")
    assert "other users can change it" in str(error.value)
    assert "Wait for any other deletions in this folder to finish" in str(error.value)
    assert "delete it yourself" not in str(error.value)
    assert str(quarantine) in caplog.text
    assert not (folder / "planted.bam").exists()
    assert planted.read_bytes() == b"planted"
    assert output.read_bytes() == b"generated"
    assert len(_acl_entries(quarantine)) == 1


@_MACOS_ACL
def test_2374_acl_writable_slot_is_never_restored_from(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "genomes"
    folder = root / "Ann" / "wgse"
    output = _make_file(folder / "calls.vcf.gz", b"generated")
    planted = _leave_in_quarantine(root, folder, "planted.bam", b"planted")
    _add_acl_entry(planted.parent, _OTHERS_MAY_CHANGE)
    guard = PathGuard([root], allow_destructive=True)

    with caplog.at_level(logging.WARNING):
        _delete(output, guard)

    assert not output.exists()
    assert not (folder / "planted.bam").exists()
    assert planted.read_bytes() == b"planted"
    assert f"Didn't restore anything from {planted.parent}" in caplog.text
    assert "other users can change it" in caplog.text


@_MACOS_ACL
def test_2423_macos_quarantine_acl_that_cannot_be_cleared_falls_back_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "genomes"
    output = _make_file(root / "Ann" / "wgse" / "calls.vcf.gz", b"generated")
    _add_acl_entry(
        output.parent, f"{_OTHERS_MAY_CHANGE},file_inherit,directory_inherit"
    )
    # Simulate an ACL write the filesystem accepts without removing the entries.
    monkeypatch.setattr(_private_folder_macos._system, "acl_set_fd_np", lambda *_: 0)

    with caplog.at_level(logging.WARNING):
        _delete(output, PathGuard([root], allow_destructive=True))

    assert not output.exists()
    assert not (output.parent / QUARANTINE_FOLDER).exists()
    assert "Deleting calls.vcf.gz in place instead" in caplog.text


@_MACOS_ACL
def test_2423_macos_acl_read_error_refuses_existing_quarantine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "genomes"
    folder = root / "Ann" / "wgse"
    output = _make_file(folder / "calls.vcf.gz", b"generated")
    left = _leave_in_quarantine(root, folder, "left.bam", b"left-behind")

    def acl_get_fd_denied(_fd: int, _acl_type: int) -> None:
        ctypes.set_errno(errno.EACCES)

    monkeypatch.setattr(
        _private_folder_macos._system, "acl_get_fd_np", acl_get_fd_denied
    )

    with pytest.raises(RequestError) as error:
        _delete(output, PathGuard([root], allow_destructive=True))

    assert (error.value.status, error.value.code) == (500, "delete_failed")
    assert f"its permissions can't be checked: [Errno {errno.EACCES}]" in str(
        error.value
    )
    assert output.read_bytes() == b"generated"
    assert left.read_bytes() == b"left-behind"
    assert not (folder / "left.bam").exists()


def _quarantine_decision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    *,
    created: bool,
    check_access: Callable[..., library_output_quarantine.FolderAccess],
) -> str:
    """Use a quarantine folder, refuse it with the reason, or delete in place."""
    root = tmp_path / "genomes"
    folder = root / "Ann" / "wgse"
    output = _make_file(folder / "calls.vcf.gz", b"generated")
    quarantine = folder / QUARANTINE_FOLDER
    if not created:
        quarantine.mkdir()
    seen_created: list[bool] = []

    def report_access(
        dir_handle: int | Path, path: Path, *, created: bool
    ) -> library_output_quarantine.FolderAccess:
        seen_created.append(created)
        return check_access(dir_handle, path, created=created)

    monkeypatch.setattr(library_output_quarantine, "folder_access", report_access)
    parts = folder.relative_to(root).parts

    with caplog.at_level(logging.WARNING):
        try:
            with (
                _directory(root, parts, pin=False) as parent,
                library_output_quarantine.pinned_output(
                    parent, output.name, output.lstat()
                ) as pinned,
            ):
                library_output_quarantine.delete_through_quarantine(
                    parent, root, parts, output.name, pinned
                )
        except RequestError as refused:
            assert seen_created == [created]
            assert (refused.status, refused.code) == (500, "delete_failed")
            assert str(quarantine) in str(refused)
            assert output.read_bytes() == b"generated"
            return str(refused)

    assert not output.exists()
    assert not quarantine.exists()
    if "in place instead" in caplog.text:
        assert seen_created == [created]
        return "in place"
    assert seen_created == [created, True]
    return "used"


@pytest.mark.parametrize(
    ("access", "created", "outcome"),
    [
        ("private", False, "used"),
        ("private", True, "used"),
        ("foreign", False, "another user owns it"),
        ("shared", False, "other users can change it"),
        ("unrestricted", False, "in place"),
        ("foreign", True, "in place"),
        ("shared", True, "in place"),
        ("unrestricted", True, "in place"),
    ],
)
def test_2252_quarantine_folder_access_decides_use_refusal_or_in_place(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    access: library_output_quarantine.FolderAccess,
    created: bool,
    outcome: str,
) -> None:
    """The decision both platforms share; Windows reports ``access`` from its DACL."""
    result = _quarantine_decision(
        tmp_path,
        monkeypatch,
        caplog,
        created=created,
        check_access=lambda _folder, _path, *, created: access,
    )

    assert outcome in result


@pytest.mark.parametrize(
    ("created", "outcome"),
    [(False, "its permissions can't be checked"), (True, "in place")],
)
def test_2252_quarantine_whose_access_check_fails_is_refused_unless_just_made(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    created: bool,
    outcome: str,
) -> None:
    def unreadable(
        _folder: object, _path: Path, *, created: bool
    ) -> library_output_quarantine.FolderAccess:
        raise PermissionError(errno.EACCES, "denied")

    result = _quarantine_decision(
        tmp_path,
        monkeypatch,
        caplog,
        created=created,
        check_access=unreadable,
    )

    assert outcome in result


def _without_permissions(
    monkeypatch: pytest.MonkeyPatch, on_chmod: Callable[[], object] = lambda: None
) -> None:
    """Act like a filesystem that ignores modes: every folder is 0777 for good."""
    real_mkdir = os.mkdir

    def mkdir(path: Any, mode: int = 0o777, *, dir_fd: int | None = None) -> None:
        real_mkdir(path, mode, dir_fd=dir_fd)
        os.chmod(path, 0o777, dir_fd=dir_fd)

    def fchmod(_descriptor: int, _mode: int) -> None:
        on_chmod()

    monkeypatch.setattr(os, "mkdir", mkdir)
    monkeypatch.setattr(os, "fchmod", fchmod)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_2252_deletes_in_place_when_no_private_quarantine_is_possible(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    root = tmp_path / "genomes"
    output = _make_file(root / "Ann" / "wgse" / "calls.vcf.gz", b"generated")
    guard = PathGuard([root], allow_destructive=True)
    _without_permissions(monkeypatch)

    with caplog.at_level(logging.WARNING):
        _delete(output, guard)

    assert not output.exists()
    assert not (output.parent / QUARANTINE_FOLDER).exists()
    assert "Deleting calls.vcf.gz in place instead" in caplog.text


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_2252_in_place_fallback_still_keeps_a_swapped_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "genomes"
    output = _make_file(root / "Ann" / "wgse" / "calls.vcf.gz", b"generated")
    guard = PathGuard([root], allow_destructive=True)
    verified = verify_regular_file_in_root(output, guard)
    _without_permissions(monkeypatch, lambda: _swap(output, b"replacement"))

    with caplog.at_level(logging.WARNING), pytest.raises(RequestError) as error:
        unlink_verified_file(verified, guard, expected_stamp=file_stamp(verified.info))

    assert (error.value.status, error.value.code) == (409, "library_changed")
    assert "in place instead" in caplog.text
    assert output.read_bytes() == b"replacement"
    assert not (output.parent / QUARANTINE_FOLDER).exists()


class _ReusedInode:
    """A stat result reporting ``st_ino`` as the inode the kernel handed back."""

    def __init__(self, info: os.stat_result, inode: int) -> None:
        self._info = info
        self.st_ino = inode

    def __getattr__(self, name: str) -> Any:
        return getattr(self._info, name)


def _inode_is_open(device: int, inode: int) -> bool:
    for name in os.listdir("/dev/fd"):
        try:
            info = os.fstat(int(name))
        except OSError:
            continue
        if (info.st_dev, info.st_ino) == (device, inode):
            return True
    return False


def _recreate_reusing_the_inode(
    monkeypatch: pytest.MonkeyPatch, path: Path, data: bytes
) -> None:
    """Delete and recreate ``path`` with its size and mtime, as ``rsync -t`` can.

    A filesystem can give the new file the freed inode of the old one, which
    no test can force. Unless something still holds the old inode open, every
    stat of the new file reports the old inode number from here on.
    """
    old = path.lstat()
    assert len(data) == old.st_size
    path.unlink()
    path.write_bytes(data)
    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
    new = path.lstat()
    if _inode_is_open(old.st_dev, old.st_ino):
        return

    def reusing(real: Callable[..., os.stat_result]) -> Callable[..., Any]:
        def stat_call(*args: Any, **kwargs: Any) -> Any:
            info = real(*args, **kwargs)
            if (info.st_dev, info.st_ino) == (new.st_dev, new.st_ino):
                return _ReusedInode(info, old.st_ino)
            return info

        return stat_call

    for name in ("stat", "lstat", "fstat"):
        monkeypatch.setattr(os, name, reusing(getattr(os, name)))


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX inode reuse; NTFS and ReFS file IDs aren't reused",
)
@pytest.mark.parametrize("deleted", ["through quarantine", "in place"])
def test_2382_file_recreated_on_the_reviewed_inode_is_not_deleted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    deleted: str,
) -> None:
    root = tmp_path / "genomes"
    output = _make_file(root / "Ann" / "wgse" / "calls.vcf.gz", b"generated")
    guard = PathGuard([root], allow_destructive=True)
    verified = verify_regular_file_in_root(output, guard)

    def recreate() -> None:
        _recreate_reusing_the_inode(monkeypatch, output, b"replaced!")

    if deleted == "in place":
        _without_permissions(monkeypatch, recreate)
    else:
        _before_first_rename(monkeypatch, recreate)

    with caplog.at_level(logging.WARNING), pytest.raises(RequestError) as error:
        unlink_verified_file(verified, guard, expected_stamp=file_stamp(verified.info))

    assert (error.value.status, error.value.code) == (409, "library_changed")
    assert ("in place instead" in caplog.text) == (deleted == "in place")
    assert output.read_bytes() == b"replaced!"
    assert not (output.parent / QUARANTINE_FOLDER).exists()


def _before_quarantine_folder(
    monkeypatch: pytest.MonkeyPatch, before: Callable[[], object]
) -> None:
    """Run ``before`` once the output is held, as its quarantine folder is made."""
    real_mkdir = os.mkdir
    calls = 0

    def mkdir(*args: Any, **kwargs: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            before()
        real_mkdir(*args, **kwargs)

    monkeypatch.setattr(os, "mkdir", mkdir)


def _rewrite_keeping_mtime(path: Path, data: bytes) -> None:
    """Rewrite ``path`` in place with its size and mtime, until its ctime moves.

    The change time comes from a coarse clock, so a rewrite right after the
    review can keep it; real edits come later.
    """
    before = path.lstat()
    assert len(data) == before.st_size
    deadline = time.monotonic() + 5
    while True:
        with path.open("r+b") as stream:
            stream.write(data)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        if path.lstat().st_ctime_ns != before.st_ctime_ns:
            return
        assert time.monotonic() < deadline, "ctime never advanced"
        time.sleep(0.005)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows checks by name")
@pytest.mark.parametrize("deleted", ["through quarantine", "in place"])
def test_2382_reviewed_file_rewritten_with_its_mtime_is_not_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deleted: str
) -> None:
    root = tmp_path / "genomes"
    output = _make_file(root / "Ann" / "wgse" / "calls.vcf.gz", b"generated")
    guard = PathGuard([root], allow_destructive=True)
    verified = verify_regular_file_in_root(output, guard)

    def rewrite() -> None:
        _rewrite_keeping_mtime(output, b"rewritten")

    if deleted == "in place":
        _without_permissions(monkeypatch, rewrite)
    else:
        _before_quarantine_folder(monkeypatch, rewrite)

    with pytest.raises(RequestError) as error:
        unlink_verified_file(verified, guard, expected_stamp=file_stamp(verified.info))

    assert (error.value.status, error.value.code) == (409, "library_changed")
    assert output.read_bytes() == b"rewritten"
    assert not (output.parent / QUARANTINE_FOLDER).exists()


def _recover(root: Path, folder: Path) -> None:
    parts = folder.relative_to(root).parts
    with _directory(root, parts, pin=False) as parent:
        library_output_quarantine.restore_quarantined_outputs(parent, root, parts)


def _restore_interrupted_after_link(
    monkeypatch: pytest.MonkeyPatch, root: Path, folder: Path, left: Path
) -> None:
    """Leave ``left`` restored under its name but still in its slot."""
    real_unlink = os.unlink

    def unlink(*args: Any, **kwargs: Any) -> None:
        raise PermissionError(errno.EACCES, "denied")

    monkeypatch.setattr(os, "unlink", unlink)
    _recover(root, folder)
    monkeypatch.setattr(os, "unlink", real_unlink)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows restores by rename")
@pytest.mark.parametrize("interrupted_by", ["crash", "failed unlink"])
def test_2382_rerun_restore_finishes_and_a_later_deletion_sticks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupted_by: str
) -> None:
    root = tmp_path / "genomes"
    folder = root / "Ann" / "wgse"
    folder.mkdir(parents=True)
    left = _leave_in_quarantine(root, folder, "left.bam", b"left-behind")
    restored = folder / "left.bam"
    if interrupted_by == "crash":
        os.link(left, restored)
    else:
        _restore_interrupted_after_link(monkeypatch, root, folder, left)
    assert left.exists() and restored.exists()
    guard = PathGuard([root], allow_destructive=True)

    _recover(root, folder)
    _recover(root, folder)
    assert restored.read_bytes() == b"left-behind"
    _delete(restored, guard)
    _recover(root, folder)

    assert not restored.exists()
    assert not (folder / QUARANTINE_FOLDER).exists()


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="Windows checks by name; root can open any file",
)
def test_2382_output_that_cannot_be_held_open_is_not_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without O_PATH an unreadable output can't be opened, as with O_EVTONLY."""
    root = tmp_path / "genomes"
    output = _make_file(root / "Ann" / "wgse" / "calls.vcf.gz", b"generated")
    output.chmod(0o200)
    guard = PathGuard([root], allow_destructive=True)
    monkeypatch.delattr(os, "O_PATH", raising=False)
    monkeypatch.delattr(os, "O_EVTONLY", raising=False)

    with pytest.raises(RequestError) as error:
        _delete(output, guard)

    assert (error.value.status, error.value.code) == (500, "delete_failed")
    assert "Delete it yourself" in str(error.value)
    output.chmod(0o600)
    assert output.read_bytes() == b"generated"
    assert not (output.parent / QUARANTINE_FOLDER).exists()

"""Quarantine a confirmed output before deleting it, so a swapped file survives.

A verified output is renamed into ``.wgse-delete-quarantine/<token>/`` inside
its own folder, which keeps it on the same filesystem, and its identity is
checked there. Only the reviewed file is deleted. Anything else goes back to
its original name without replacing what may have appeared there since. If a
crash leaves files in the quarantine folder, the next deletion in that folder
puts them back, or logs where they are when their name is taken again.
"""

from __future__ import annotations

import contextlib
import logging
import os
import stat
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from wgsextract_cli.core.paths import retry_windows_file_in_use

from .library import _linked, file_stamp
from .library_browse import _directory, _entry_info
from .operations import RequestError

QUARANTINE_FOLDER = ".wgse-delete-quarantine"


@dataclass(frozen=True)
class _Slot:
    """One private per-deletion folder inside the quarantine folder."""

    handle: int | Path
    path: Path


def moved_file_identity(info: os.stat_result) -> tuple[int, ...]:
    """Device, inode, size and mtime from ``file_stamp``.

    Renaming updates the change time on POSIX, so a moved file can only be
    matched on the rest of its stamp.
    """
    return file_stamp(info)[:4]


def _changed() -> RequestError:
    return RequestError(
        409,
        "library_changed",
        "The file changed before deletion. Refresh and review it again.",
    )


def deletion_error(error: OSError, name: str) -> RequestError:
    """Map an OSError from deleting ``name`` to its request error."""
    if isinstance(error, FileNotFoundError):
        return _changed()
    return RequestError(500, "delete_failed", f"Could not delete {name}: {error}")


def _open_child_directory(parent: int, name: str) -> int:
    if sys.platform == "win32":
        raise OSError("Descriptor-relative folders require POSIX.")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    return os.open(name, flags, dir_fd=parent)


def _require_private(descriptor: int, path: Path) -> None:
    if sys.platform == "win32":
        return
    info = os.fstat(descriptor)
    if info.st_uid != os.geteuid():
        raise RequestError(
            500,
            "delete_failed",
            f"Refusing to delete through {path}: another user owns it.",
        )
    if stat.S_IMODE(info.st_mode) & 0o077:
        os.fchmod(descriptor, 0o700)


@contextmanager
def _quarantine_slot(
    parent: int | Path, root: Path, folder: tuple[str, ...]
) -> Iterator[_Slot]:
    """Create a private slot in ``folder``'s quarantine; remove it once empty."""
    token = uuid4().hex
    quarantine_path = root.joinpath(*folder, QUARANTINE_FOLDER)
    slot_path = quarantine_path / token
    if sys.platform != "win32":
        assert isinstance(parent, int)
        with contextlib.suppress(FileExistsError):
            os.mkdir(QUARANTINE_FOLDER, 0o700, dir_fd=parent)
        quarantine = _open_child_directory(parent, QUARANTINE_FOLDER)
        try:
            _require_private(quarantine, quarantine_path)
            os.mkdir(token, 0o700, dir_fd=quarantine)
            try:
                slot = _open_child_directory(quarantine, token)
                try:
                    yield _Slot(slot, slot_path)
                finally:
                    os.close(slot)
            finally:
                # Fails, and keeps the slot, while anything is left in it.
                with contextlib.suppress(OSError):
                    os.rmdir(token, dir_fd=quarantine)
        finally:
            os.close(quarantine)
            with contextlib.suppress(OSError):
                os.rmdir(QUARANTINE_FOLDER, dir_fd=parent)
        return
    assert isinstance(parent, Path)
    with contextlib.suppress(FileExistsError):
        (parent / QUARANTINE_FOLDER).mkdir()
    # Unpinned: Windows refuses to rename into a folder held without write
    # sharing. The held chain still refuses reparse points and replacement.
    with _directory(root, (*folder, QUARANTINE_FOLDER), pin=False):
        (parent / QUARANTINE_FOLDER / token).mkdir()
        try:
            with _directory(
                root, (*folder, QUARANTINE_FOLDER, token), pin=False
            ) as slot_handle:
                yield _Slot(slot_handle, slot_path)
        finally:
            with contextlib.suppress(OSError):
                (parent / QUARANTINE_FOLDER / token).rmdir()
    with contextlib.suppress(OSError):
        (parent / QUARANTINE_FOLDER).rmdir()


def _move_into_slot(parent: int | Path, slot: int | Path, name: str) -> None:
    if sys.platform != "win32":
        assert isinstance(parent, int) and isinstance(slot, int)
        # The slot is new and private, so nothing there can be replaced.
        os.rename(name, name, src_dir_fd=parent, dst_dir_fd=slot)
        return
    assert isinstance(parent, Path) and isinstance(slot, Path)
    source, target = parent / name, slot / name
    retry_windows_file_in_use(lambda: os.rename(source, target))


def _delete_from_slot(slot: int | Path, name: str) -> None:
    if sys.platform != "win32":
        assert isinstance(slot, int)
        os.unlink(name, dir_fd=slot)
        return
    assert isinstance(slot, Path)
    target = slot / name
    retry_windows_file_in_use(target.unlink)


def _restore_from_slot(slot: int | Path, parent: int | Path, name: str) -> bool:
    """Move ``name`` back to ``parent`` unless that name is taken; True on success."""
    if sys.platform != "win32":
        assert isinstance(parent, int) and isinstance(slot, int)
        # A hard link never replaces an existing name. Directories, and
        # filesystems without hard links, stay in quarantine instead.
        try:
            os.link(
                name, name, src_dir_fd=slot, dst_dir_fd=parent, follow_symlinks=False
            )
        except (OSError, NotImplementedError):
            return False
        os.unlink(name, dir_fd=slot)
        return True
    assert isinstance(parent, Path) and isinstance(slot, Path)
    source, target = slot / name, parent / name
    # Windows rename without MOVEFILE_REPLACE_EXISTING never replaces a name.
    try:
        retry_windows_file_in_use(lambda: os.rename(source, target))
    except OSError:
        return False
    return True


def _left_in_quarantine(path: Path, original: Path) -> RequestError:
    return RequestError(
        500,
        "delete_restore_failed",
        f"{original.name} changed before deletion and was moved aside to {path}. "
        f"It couldn't be put back automatically, because {original} exists again "
        "or this filesystem can't do it without risking a replacement. "
        "Move it back yourself.",
    )


def delete_through_quarantine(
    parent: int | Path,
    root: Path,
    folder: tuple[str, ...],
    name: str,
    identity: tuple[int, ...],
) -> None:
    """Delete ``name`` from the held ``parent`` only if it is still ``identity``.

    ``identity`` is ``moved_file_identity`` of the reviewed file. A mismatch is
    restored and reported as ``library_changed``; a file whose original name
    has been taken meanwhile stays in quarantine and the error names it.
    """
    with _quarantine_slot(parent, root, folder) as slot:
        # Mapped here: on Windows the slot's held folders report any OSError
        # crossing them as a denial.
        try:
            _delete_through_slot(slot, parent, root, folder, name, identity)
        except OSError as error:
            raise deletion_error(error, name) from None


def _delete_through_slot(
    slot: _Slot,
    parent: int | Path,
    root: Path,
    folder: tuple[str, ...],
    name: str,
    identity: tuple[int, ...],
) -> None:
    _move_into_slot(parent, slot.handle, name)
    failure: BaseException
    try:
        moved = _entry_info(slot.handle, name)
        if (
            not _linked(moved)
            and stat.S_ISREG(moved.st_mode)
            and moved_file_identity(moved) == identity
        ):
            _delete_from_slot(slot.handle, name)
            return
        failure = _changed()
    except BaseException as error:
        failure = error
    if not _restore_from_slot(slot.handle, parent, name):
        raise _left_in_quarantine(
            slot.path / name, root.joinpath(*folder, name)
        ) from failure
    raise failure


def _restore_slot(slot: _Slot, parent: int | Path, original: Path) -> None:
    for name in os.listdir(slot.handle):
        if _restore_from_slot(slot.handle, parent, name):
            logging.warning(
                f"Restored {original / name} from an interrupted output deletion."
            )
        else:
            logging.warning(
                f"An interrupted output deletion left {slot.path / name}; "
                f"it couldn't be put back at {original / name}, so move it back "
                "yourself."
            )


def restore_quarantined_outputs(
    parent: int | Path, root: Path, folder: tuple[str, ...]
) -> None:
    """Put back whatever an interrupted deletion left in ``folder``'s quarantine.

    Never deletes a file; entries whose name is taken again are left and logged.
    """
    quarantine_path = root.joinpath(*folder, QUARANTINE_FOLDER)
    original = root.joinpath(*folder)
    try:
        if sys.platform != "win32":
            assert isinstance(parent, int)
            try:
                quarantine = _open_child_directory(parent, QUARANTINE_FOLDER)
            except FileNotFoundError:
                return
            try:
                for token in os.listdir(quarantine):
                    try:
                        slot = _open_child_directory(quarantine, token)
                    except OSError:
                        continue
                    try:
                        _restore_slot(
                            _Slot(slot, quarantine_path / token), parent, original
                        )
                    finally:
                        os.close(slot)
                    with contextlib.suppress(OSError):
                        os.rmdir(token, dir_fd=quarantine)
            finally:
                os.close(quarantine)
            with contextlib.suppress(OSError):
                os.rmdir(QUARANTINE_FOLDER, dir_fd=parent)
            return
        assert isinstance(parent, Path)
        try:
            info = _entry_info(parent, QUARANTINE_FOLDER)
        except FileNotFoundError:
            return
        if _linked(info) or not stat.S_ISDIR(info.st_mode):
            return
        with _directory(root, (*folder, QUARANTINE_FOLDER), pin=False):
            for token in os.listdir(quarantine_path):
                try:
                    with _directory(
                        root, (*folder, QUARANTINE_FOLDER, token), pin=False
                    ) as slot_handle:
                        _restore_slot(
                            _Slot(slot_handle, quarantine_path / token),
                            parent,
                            original,
                        )
                except RequestError:
                    continue
                with contextlib.suppress(OSError):
                    (quarantine_path / token).rmdir()
        with contextlib.suppress(OSError):
            quarantine_path.rmdir()
    except (OSError, RequestError) as error:
        logging.warning(f"Couldn't check {quarantine_path} for leftovers: {error}")

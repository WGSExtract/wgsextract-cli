"""Quarantine a confirmed output before deleting it, so a swapped file survives.

A verified output is renamed into ``.wgse-delete-quarantine/<token>/`` inside
its own folder, which keeps it on the same filesystem, and its identity is
checked there. Only the reviewed file is deleted. Anything else goes back to
its original name without replacing what may have appeared there since. On
POSIX the reviewed file is held open from its check until it is deleted, so
on local filesystems no file recreated meanwhile can reuse its inode and pass
as it (#2382); a file that can't be held open isn't deleted. If a
crash leaves files in the quarantine folder, the next deletion in that folder
puts them back, or logs where they are when their name is taken again; a
restore interrupted after its link is finished, not kept twice.
Each deletion locks its slot before making it and until it is gone, and
only slots whose lock can be taken are restored from, so a deletion running
in another server process never has its file put back.

The quarantine folder and each slot must be owned by the current user and
closed to other users: mode 0700 on POSIX, with no extended ACL entries on
macOS (#2374), and a protected owner-only DACL on Windows. A folder that
another user owns or can change, by its mode or a macOS ACL entry, is never
used or restored from. Where no such folder can be made, as on a filesystem
without permissions, the output is checked once more and deleted by name
instead.
"""

from __future__ import annotations

import contextlib
import errno
import logging
import os
import stat
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import uuid4

from wgsextract_cli.core.file_lock import try_local_lock
from wgsextract_cli.core.paths import retry_windows_file_in_use

from .library import _linked, file_stamp
from .library_browse import _directory, _entry_info
from .request_validation import RequestError

if sys.platform == "win32":
    from ._private_folder_windows import (
        create_owner_only_folder,
        windows_folder_access,
    )
if sys.platform == "darwin":
    from ._private_folder_macos import macos_folder_acl

QUARANTINE_FOLDER = ".wgse-delete-quarantine"
_SLOT_LOCK_SUFFIX = ".lock"

FolderAccess = Literal["private", "foreign", "shared", "unrestricted"]


class _QuarantineUnavailable(Exception):
    """A quarantine folder this deletion made can't be made owner-only."""


@dataclass(frozen=True)
class QuarantineSlot:
    """One private per-deletion folder inside the quarantine folder."""

    handle: int | Path
    path: Path


@dataclass(frozen=True)
class PinnedOutput:
    """The output a deletion checked, with the descriptor that keeps its inode.

    ``descriptor`` is None on Windows, where ``info`` comes from the file's
    name instead.
    """

    descriptor: int | None
    info: os.stat_result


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


@contextmanager
def pinned_output(
    parent: int | Path, name: str, listed: os.stat_result
) -> Iterator[PinnedOutput]:
    """Hold ``name``, which ``listed`` showed as a regular file, open until exit.

    While the descriptor is open, a local filesystem can't give the file's
    inode to another file, so on local filesystems a file deleted and
    recreated with the same size and mtime can't take its device and inode
    number. A network filesystem such as NFS can still reuse it when another
    client deletes the file. Linux opens with ``O_PATH`` and macOS with
    ``O_EVTONLY``, asking for no file data, so an online-only output isn't
    fetched. A file that still can't be opened, such as an unreadable file
    on macOS, where ``O_EVTONLY`` needs read permission, is refused rather
    than deleted unverified. Windows checks by name: a descriptor opened there
    would refuse the move into quarantine, and the NTFS and ReFS file IDs
    that ``st_ino`` reports aren't given to a new file.
    """
    if sys.platform == "win32":
        yield PinnedOutput(None, listed)
        return
    assert isinstance(parent, int)
    access = getattr(os, "O_PATH", getattr(os, "O_EVTONLY", os.O_RDONLY))
    flags = os.O_NOFOLLOW | os.O_NONBLOCK | access
    try:
        descriptor = os.open(name, flags, dir_fd=parent)
    except PermissionError as error:
        raise RequestError(
            500,
            "delete_failed",
            f"Could not delete {name}: it can't be opened to check that it is "
            f"the reviewed file ({error.strerror}). Delete it yourself if you "
            "still want it gone.",
        ) from None
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise _changed() from None
        raise
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != (
            listed.st_dev,
            listed.st_ino,
        ):
            raise _changed()
        yield PinnedOutput(descriptor, info)
    finally:
        os.close(descriptor)


def _is_reviewed(info: os.stat_result, output: PinnedOutput) -> bool:
    """True when ``info``, read after a move, is the checked output unchanged.

    The held descriptor rules out a recreated file on the reviewed inode, so
    a matching device and inode number is the reviewed file itself.
    """
    if _linked(info) or not stat.S_ISREG(info.st_mode):
        return False
    identity = moved_file_identity(info)
    if identity != moved_file_identity(output.info):
        return False
    if output.descriptor is None:
        return True
    return moved_file_identity(os.fstat(output.descriptor)) == identity


def _check_unchanged(output: PinnedOutput) -> None:
    """Refuse unless the held file still has its full reviewed stamp.

    Run before the move, which changes the change time: a reviewed file
    rewritten in place with its mtime put back still has a new ctime.
    """
    if output.descriptor is not None and file_stamp(
        os.fstat(output.descriptor)
    ) != file_stamp(output.info):
        raise _changed()


def _open_child_directory(parent: int, name: str) -> int:
    if sys.platform == "win32":
        raise OSError("Descriptor-relative folders require POSIX.")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    return os.open(name, flags, dir_fd=parent)


def _refused(
    path: Path,
    reason: str,
    *,
    advice: str = "Check what's in it, then move or delete it yourself.",
) -> RequestError:
    return RequestError(
        500, "delete_failed", f"Refusing to use {path}: {reason}. {advice}"
    )


def folder_access(folder: int | Path, path: Path, *, created: bool) -> FolderAccess:
    """Classify a quarantine folder's OS access and tighten POSIX modes and ACLs."""
    if sys.platform == "win32":
        return windows_folder_access(path)
    else:
        assert isinstance(folder, int)
        info = os.fstat(folder)
        if info.st_uid != os.geteuid():
            return "foreign"
        mode = stat.S_IMODE(info.st_mode)
        if mode & 0o022 and not created:
            return "shared"
        if sys.platform == "darwin":
            acl = macos_folder_acl(folder, created=created)
            if acl != "private":
                return acl
        if mode & 0o077:
            os.fchmod(folder, 0o700)
            if stat.S_IMODE(os.fstat(folder).st_mode) & 0o077:
                return "unrestricted"
        return "private"


def _require_private(folder: int | Path, path: Path, *, created: bool) -> None:
    """Refuse a quarantine folder another user owns or can change, else tighten it.

    POSIX folders become 0700, and macOS ones lose their ACL entries;
    Windows ones must keep the owner-only DACL they were created with. A
    folder that already existed and that other users could write to, or
    whose permissions can't be read, may hold their files, so it is neither
    used nor restored from; tightening it would only hide that. ``created``
    marks a folder this deletion just made: if that one can't be made
    owner-only, as on a filesystem without permissions,
    ``_QuarantineUnavailable`` tells the deletion to fall back to deleting in
    place.
    """
    try:
        access = folder_access(folder, path, created=created)
    except OSError as error:
        if not created:
            raise _refused(path, f"its permissions can't be checked: {error}") from None
        raise _QuarantineUnavailable(f"{path} can't be made private: {error}") from None
    if access == "private":
        return
    if not created and access == "foreign":
        raise _refused(path, "another user owns it")
    if not created and access == "shared":
        # On macOS a concurrent deletion may not have cleared inherited ACLs yet.
        raise _refused(
            path,
            "other users can change it",
            advice="Wait for any other deletions in this folder to finish, then retry. "
            "If it still fails, check what's in the quarantine before moving it "
            "somewhere safe.",
        )
    raise _QuarantineUnavailable(f"{path} can't be made private")


def _created(make: Callable[[], None]) -> bool:
    """Run ``make``; False when the folder it makes already exists."""
    try:
        make()
    except FileExistsError:
        return False
    return True


def _set_up_slot(make: Callable[[], None], quarantine_path: Path) -> None:
    """Run ``make``, refusing the quarantine folder if it fails.

    Mapped here: on Windows the held quarantine folder reports any OSError
    crossing it as a denial.
    """
    try:
        make()
    except OSError as error:
        raise _refused(
            quarantine_path, f"a deletion slot can't be set up in it: {error}"
        ) from None


def _create_slot_lock(quarantine: int | Path, lock: str) -> None:
    flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    if isinstance(quarantine, int):
        descriptor = os.open(lock, flags, 0o600, dir_fd=quarantine)
    else:
        descriptor = os.open(quarantine / lock, flags, 0o600)
    os.close(descriptor)


def _try_slot_lock(
    quarantine: int | Path, lock: str
) -> contextlib.AbstractContextManager[bool]:
    if isinstance(quarantine, int):
        return try_local_lock(lock, dir_fd=quarantine)
    return try_local_lock(quarantine / lock)


def _removed(remove: Callable[[], None]) -> bool:
    """Run ``remove``; False while something is left in the slot."""
    try:
        remove()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


@contextmanager
def _locked_slot(
    quarantine: int | Path,
    quarantine_path: Path,
    token: str,
    make: Callable[[], None],
    remove: Callable[[], None],
) -> Iterator[None]:
    """Make ``token``'s slot under its lock, and hold the lock until it is gone.

    The lock is taken before the slot exists, and recovery restores only
    from slots whose lock it can take, so it never restores from a running
    deletion. A slot left holding a file keeps its lock file, for a later
    recovery to take. Where locks aren't supported, ``_QuarantineUnavailable``
    falls back to deleting in place.
    """
    lock = token + _SLOT_LOCK_SUFFIX
    _set_up_slot(lambda: _create_slot_lock(quarantine, lock), quarantine_path)
    remove_lock = True
    try:
        with contextlib.ExitStack() as locked:
            try:
                held = locked.enter_context(_try_slot_lock(quarantine, lock))
            except OSError as error:
                raise _QuarantineUnavailable(
                    f"{quarantine_path} can't hold a lock: {error}"
                ) from None
            if not held:
                remove_lock = False
                raise _refused(quarantine_path, f"another process holds {lock}")
            _set_up_slot(make, quarantine_path)
            try:
                yield
            finally:
                # Fails, and keeps the slot, while anything is left in it.
                remove_lock = _removed(remove)
    finally:
        if remove_lock:
            with contextlib.suppress(OSError):
                _unlink_entry(quarantine, lock)


@contextmanager
def _held_quarantine_folder(
    root: Path, parts: tuple[str, ...], path: Path
) -> Iterator[int | Path]:
    """Hold ``parts`` unpinned, refusing it when ``_directory`` can't open it.

    Unpinned: Windows refuses to rename into a folder held without write
    sharing. The held chain still refuses reparse points and replacement, so
    the security checks by path see held folders. Another user's owner-only
    quarantine can't be opened at all; that is refused like any other
    quarantine this user can't trust, not reported as a denied location.
    """
    with contextlib.ExitStack() as held:
        try:
            handle = held.enter_context(_directory(root, parts, pin=False))
        except RequestError as error:
            if error.status not in (403, 404):
                raise
            raise _refused(path, "it can't be opened") from None
        yield handle


@contextmanager
def quarantine_slot(
    parent: int | Path, root: Path, folder: tuple[str, ...]
) -> Iterator[QuarantineSlot]:
    """Create a private slot in ``folder``'s quarantine; remove it once empty."""
    token = uuid4().hex
    quarantine_path = root.joinpath(*folder, QUARANTINE_FOLDER)
    slot_path = quarantine_path / token
    if sys.platform != "win32":
        assert isinstance(parent, int)
        created = _created(lambda: os.mkdir(QUARANTINE_FOLDER, 0o700, dir_fd=parent))
        quarantine = _open_child_directory(parent, QUARANTINE_FOLDER)
        try:
            _require_private(quarantine, quarantine_path, created=created)
            with _locked_slot(
                quarantine,
                quarantine_path,
                token,
                lambda: os.mkdir(token, 0o700, dir_fd=quarantine),
                lambda: os.rmdir(token, dir_fd=quarantine),
            ):
                slot = _open_child_directory(quarantine, token)
                try:
                    _require_private(slot, slot_path, created=True)
                    yield QuarantineSlot(slot, slot_path)
                finally:
                    os.close(slot)
        finally:
            os.close(quarantine)
            with contextlib.suppress(OSError):
                os.rmdir(QUARANTINE_FOLDER, dir_fd=parent)
    else:
        created = _created(lambda: create_owner_only_folder(quarantine_path))
        try:
            with _held_quarantine_folder(
                root, (*folder, QUARANTINE_FOLDER), quarantine_path
            ):
                _require_private(quarantine_path, quarantine_path, created=created)
                with (
                    _locked_slot(
                        quarantine_path,
                        quarantine_path,
                        token,
                        lambda: create_owner_only_folder(slot_path),
                        slot_path.rmdir,
                    ),
                    _held_quarantine_folder(
                        root, (*folder, QUARANTINE_FOLDER, token), slot_path
                    ) as slot_handle,
                ):
                    _require_private(slot_handle, slot_path, created=True)
                    yield QuarantineSlot(slot_handle, slot_path)
        finally:
            with contextlib.suppress(OSError):
                quarantine_path.rmdir()


def _move_into_slot(parent: int | Path, slot: int | Path, name: str) -> None:
    if sys.platform != "win32":
        assert isinstance(parent, int) and isinstance(slot, int)
        # The slot is new and private, so nothing there can be replaced.
        os.rename(name, name, src_dir_fd=parent, dst_dir_fd=slot)
        return
    assert isinstance(parent, Path) and isinstance(slot, Path)
    source, target = parent / name, slot / name
    retry_windows_file_in_use(lambda: os.rename(source, target))


def _unlink_entry(folder: int | Path, name: str) -> None:
    if sys.platform != "win32":
        assert isinstance(folder, int)
        os.unlink(name, dir_fd=folder)
        return
    assert isinstance(folder, Path)
    target = folder / name
    retry_windows_file_in_use(target.unlink)


def _already_restored(slot: int, parent: int, name: str) -> bool:
    """True when ``parent``'s ``name`` is the very file ``slot`` holds.

    A restore stopped between its link and its unlink leaves both names on
    one inode.
    """
    try:
        kept = _entry_info(slot, name)
        there = _entry_info(parent, name)
    except OSError:
        return False
    return (kept.st_dev, kept.st_ino) == (there.st_dev, there.st_ino)


def _restore_from_slot(
    slot: int | Path, parent: int | Path, name: str
) -> Exception | None:
    """Move ``name`` back to ``parent`` without replacing anything there.

    Returns None on success, else the error that kept it in the slot. Safe to
    run again after an interrupted restore: on POSIX, a name that already
    refers to the slot's file only loses its quarantine link; Windows
    restores with a single rename.
    """
    if sys.platform != "win32":
        assert isinstance(parent, int) and isinstance(slot, int)
        # A hard link never replaces an existing name. Directories, files
        # another user owns under protected_hardlinks, and filesystems
        # without hard links stay in quarantine instead.
        try:
            os.link(
                name, name, src_dir_fd=slot, dst_dir_fd=parent, follow_symlinks=False
            )
        except FileExistsError as error:
            if not _already_restored(slot, parent, name):
                return error
        except (OSError, NotImplementedError) as error:
            return error
        os.unlink(name, dir_fd=slot)
        return None
    assert isinstance(parent, Path) and isinstance(slot, Path)
    source, target = slot / name, parent / name
    # Windows rename without MOVEFILE_REPLACE_EXISTING never replaces a name.
    try:
        retry_windows_file_in_use(lambda: os.rename(source, target))
    except OSError as error:
        return error
    return None


def _left_in_quarantine(path: Path, original: Path, reason: Exception) -> RequestError:
    return RequestError(
        500,
        "delete_restore_failed",
        f"{original.name} changed before deletion and was moved aside to {path}. "
        f"Putting it back at {original} failed ({reason}); a restore never "
        "replaces anything, so move it back yourself.",
    )


def delete_through_quarantine(
    parent: int | Path,
    root: Path,
    folder: tuple[str, ...],
    name: str,
    output: PinnedOutput,
) -> None:
    """Delete ``name`` from the held ``parent`` only if it is still ``output``.

    ``output`` is the reviewed file, held open by ``pinned_output`` until this
    returns. A mismatch is restored and reported as ``library_changed``; a
    file whose original name has been taken meanwhile stays in quarantine and
    the error names it.
    """
    try:
        with quarantine_slot(parent, root, folder) as slot:
            # Mapped here: on Windows the slot's held folders report any
            # OSError crossing them as a denial.
            try:
                _delete_through_slot(slot, parent, root, folder, name, output)
            except OSError as error:
                raise deletion_error(error, name) from None
    except _QuarantineUnavailable as unavailable:
        logging.warning(f"Deleting {name} in place instead: {unavailable}.")
        _delete_in_place(parent, root, folder, name, output)


def _delete_in_place(
    parent: int | Path,
    root: Path,
    folder: tuple[str, ...],
    name: str,
    output: PinnedOutput,
) -> None:
    """Check ``name`` once more, then unlink it by name: the pre-#2252 deletion.

    Used only where no owner-only quarantine is possible. A file swapped in
    between this check and the unlink is still deleted unreviewed. On Windows
    the folder is pinned meanwhile, which refuses renames into it but not a
    file deleted and created again under the same name.
    """
    with contextlib.ExitStack() as pinned:
        if sys.platform == "win32":
            pinned.enter_context(_directory(root, folder, pin=True))
        # Mapped here: the pinned folder reports any OSError as a denial.
        try:
            _check_unchanged(output)
            if not _is_reviewed(_entry_info(parent, name), output):
                raise _changed()
            _unlink_entry(parent, name)
        except OSError as error:
            raise deletion_error(error, name) from None


def _delete_through_slot(
    slot: QuarantineSlot,
    parent: int | Path,
    root: Path,
    folder: tuple[str, ...],
    name: str,
    output: PinnedOutput,
) -> None:
    _check_unchanged(output)
    _move_into_slot(parent, slot.handle, name)
    failure: BaseException
    try:
        if _is_reviewed(_entry_info(slot.handle, name), output):
            _unlink_entry(slot.handle, name)
            return
        failure = _changed()
    except BaseException as error:
        failure = error
    kept = _restore_from_slot(slot.handle, parent, name)
    if kept is not None:
        raise _left_in_quarantine(
            slot.path / name, root.joinpath(*folder, name), kept
        ) from failure
    raise failure


def _restore_slot(slot: QuarantineSlot, parent: int | Path, original: Path) -> bool:
    """Put back what ``slot`` holds; False, restoring nothing, unless it is private."""
    try:
        _require_private(slot.handle, slot.path, created=False)
    except (RequestError, _QuarantineUnavailable) as refused:
        logging.warning(f"Didn't restore anything from {slot.path}: {refused}")
        return False
    for name in os.listdir(slot.handle):
        kept = _restore_from_slot(slot.handle, parent, name)
        if kept is None:
            logging.warning(
                f"Restored {original / name} from an interrupted output deletion."
            )
        else:
            logging.warning(
                f"An interrupted output deletion left {slot.path / name}; "
                f"putting it back at {original / name} failed ({kept}), so move "
                "it back yourself."
            )
    return True


def _restore_named_slot(
    quarantine: int | Path,
    root: Path,
    folder: tuple[str, ...],
    token: str,
    parent: int | Path,
) -> bool:
    """``_restore_slot`` for ``token``; True when that slot is already gone."""
    slot_path = root.joinpath(*folder, QUARANTINE_FOLDER, token)
    original = root.joinpath(*folder)
    if sys.platform != "win32":
        assert isinstance(quarantine, int)
        try:
            slot = _open_child_directory(quarantine, token)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        try:
            return _restore_slot(QuarantineSlot(slot, slot_path), parent, original)
        finally:
            os.close(slot)
    try:
        with _directory(
            root, (*folder, QUARANTINE_FOLDER, token), pin=False
        ) as slot_handle:
            return _restore_slot(
                QuarantineSlot(slot_handle, slot_path), parent, original
            )
    except RequestError as error:
        return error.status == 404


def _recover_slot(
    quarantine: int | Path,
    root: Path,
    folder: tuple[str, ...],
    token: str,
    parent: int | Path,
) -> None:
    """Restore ``token``'s slot unless a running deletion holds its lock.

    A slot that ends up empty is removed with its lock file. One whose lock
    file is missing or can't be locked wasn't left by a deletion this
    recovery can tell has ended, so it is skipped and logged.
    """
    slot_path = root.joinpath(*folder, QUARANTINE_FOLDER, token)
    lock = token + _SLOT_LOCK_SUFFIX
    removed = False
    with contextlib.ExitStack() as locked:
        try:
            held = locked.enter_context(_try_slot_lock(quarantine, lock))
        except OSError as error:
            logging.warning(
                f"Didn't restore anything from {slot_path}: its lock {lock} "
                f"can't be taken: {error}"
            )
            return
        if not held:
            logging.info(f"Skipped {slot_path}: another deletion is using it.")
            return
        if _restore_named_slot(quarantine, root, folder, token, parent):
            if isinstance(quarantine, int):
                removed = _removed(lambda: os.rmdir(token, dir_fd=quarantine))
            else:
                removed = _removed((quarantine / token).rmdir)
    if removed:
        with contextlib.suppress(OSError):
            _unlink_entry(quarantine, lock)


def restore_quarantined_outputs(
    parent: int | Path, root: Path, folder: tuple[str, ...]
) -> None:
    """Put back whatever an interrupted deletion left in ``folder``'s quarantine.

    Never deletes a file; entries whose name is taken again are left and logged.
    Nothing is restored from a quarantine folder or slot that another user
    owns or can change; the quarantine folder's refusal is logged here and
    fails the deletion that follows. Slots of deletions still running, in
    this or another process, are skipped.
    """
    quarantine_path = root.joinpath(*folder, QUARANTINE_FOLDER)
    try:
        if sys.platform != "win32":
            assert isinstance(parent, int)
            try:
                quarantine = _open_child_directory(parent, QUARANTINE_FOLDER)
            except FileNotFoundError:
                return
            try:
                _require_private(quarantine, quarantine_path, created=False)
                for token in os.listdir(quarantine):
                    if not token.endswith(_SLOT_LOCK_SUFFIX):
                        _recover_slot(quarantine, root, folder, token, parent)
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
            _require_private(quarantine_path, quarantine_path, created=False)
            for token in os.listdir(quarantine_path):
                if not token.endswith(_SLOT_LOCK_SUFFIX):
                    _recover_slot(quarantine_path, root, folder, token, parent)
        with contextlib.suppress(OSError):
            quarantine_path.rmdir()
    except (OSError, RequestError, _QuarantineUnavailable) as error:
        logging.warning(f"Couldn't check {quarantine_path} for leftovers: {error}")

"""Publish completed outputs without replacing previous files on failure."""

import contextlib
import ctypes
import errno
import hashlib
import json
import logging
import os
import shutil
import stat
import sys
import tempfile
import unicodedata
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextvars import ContextVar
from pathlib import Path
from typing import BinaryIO

from wgsextract_cli.core._atomic_write import _atomic_write_impl
from wgsextract_cli.core.alignment._index_sidecars import retired_alignment_indexes
from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.paths import PathInput
from wgsextract_cli.core.sidecar_permissions import apply_source_read_mode

_enabled: ContextVar[bool | None] = ContextVar("atomic_outputs", default=None)
_publication_locks: ContextVar[contextlib.ExitStack | None] = ContextVar(
    "publication_locks", default=None
)
_INDEX_EXTENSIONS = {".bai", ".crai", ".csi", ".fai", ".gzi", ".tbi"}


@contextlib.contextmanager
def output_publication_scope() -> Iterator[None]:
    """Retain output-set locks until this invocation writes its result manifest."""
    with contextlib.ExitStack() as locks:
        token = _publication_locks.set(locks)
        try:
            yield
        finally:
            _publication_locks.reset(token)


def atomic_outputs_enabled() -> bool:
    from wgsextract_cli.core.config import settings

    override = _enabled.get()
    return bool(settings.get("atomic_outputs", False)) if override is None else override


@contextlib.contextmanager
def atomic_output_mode(enabled: bool) -> Iterator[None]:
    token = _enabled.set(enabled)
    try:
        yield
    finally:
        _enabled.reset(token)


@contextlib.contextmanager
def safe_output(
    path: PathInput,
    *,
    before_replace: Callable[[], None] | None = None,
    finalize: Callable[[], None] | None = None,
) -> Iterator[str]:
    if atomic_outputs_enabled():
        with atomic_output(
            path, before_replace=before_replace, finalize=finalize
        ) as staged:
            yield staged
    else:
        yield str(path)
        if finalize is not None:
            finalize()


def _indexes(path: Path) -> list[Path]:
    indexes = [
        Path(str(path) + ext) for ext in (".bai", ".crai", ".csi", ".tbi", ".idx")
    ]
    alternate = {".bam": ".bai", ".cram": ".crai"}.get(path.suffix.lower())
    if alternate:
        indexes.extend((path.with_suffix(alternate), path.with_suffix(".csi")))
    return indexes


def _file_identity(path: Path) -> list[int]:
    info = path.stat()
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


@contextlib.contextmanager
def atomic_output(
    path: PathInput,
    *,
    retire_indexes: bool = True,
    staging_directory: Path | None = None,
    preserve_permissions: bool = False,
    before_replace: Callable[[], None] | None = None,
    private_staging: bool = False,
    finalize: Callable[[], None] | None = None,
) -> Iterator[str]:
    """Keep previous data and indexes until publication and ``finalize`` succeed."""
    final = Path(path)
    suffix = "".join(final.suffixes)
    base = final.name[: -len(suffix)] if suffix else final.name
    private_dir: tempfile.TemporaryDirectory[str] | None = None
    if private_staging and staging_directory is None:
        private_dir = tempfile.TemporaryDirectory(
            dir=final.parent, prefix=".wgse_stage_"
        )
        stage_root: Path | None = Path(private_dir.name)
    else:
        stage_root = staging_directory
    staged = final.with_name(f".{base}.{uuid.uuid4().hex}.partial{suffix}")
    if stage_root is not None:
        staged = stage_root / staged.name
    retired: list[tuple[Path, Path]] = []
    publishing_indexes: list[tuple[Path, Path]] = []
    published: set[Path] = set()
    previous = Path(f"{staged}.previous")
    publishing_primary = False
    replaced = False
    indexes = _indexes(final) if retire_indexes else []
    owned_indexes = set(indexes)
    if retire_indexes and final.suffix.lower() in (".bam", ".cram"):
        pub_mod = sys.modules.get(f"{__package__}.alignment.publication")
        retired_fn = getattr(
            pub_mod, "retired_alignment_indexes", retired_alignment_indexes
        )
        owned_indexes = set(retired_fn(final))
    try:
        yield str(staged)
        if not staged.is_file():
            raise WGSExtractError(f"Output writer did not produce {final}")
        try:
            written = [
                ext
                for ext in (".bai", ".crai", ".csi", ".tbi")
                if Path(str(staged) + ext).is_file()
            ]
            if preserve_permissions:
                modes: list[tuple[Path, Path]] = [(final, staged)]
                for ext in written:
                    old_index = Path(f"{final}{ext}")
                    if not old_index.is_file() and (final.suffix.lower(), ext) in (
                        (".bam", ".bai"),
                        (".cram", ".crai"),
                    ):
                        old_index = final.with_suffix(ext)
                    staged_index = Path(f"{staged}{ext}")
                    if old_index.is_file():
                        modes.append((old_index, staged_index))
                    elif final.is_file():
                        apply_source_read_mode(staged_index, final)
                for old, new in modes:
                    try:
                        info = old.stat()
                    except FileNotFoundError:
                        continue
                    if stat.S_ISREG(info.st_mode):
                        _preserve_output_permissions(old, new, info)
            if (written or finalize is not None) and final.is_file():
                try:
                    os.link(final, previous)
                except OSError:
                    if staging_directory is not None:
                        # Crash recovery needs the original file ID, whereas
                        # rollback after a failed rename needs the bytes too.
                        identity = _file_identity(final)
                        if not identity[1]:
                            raise
                        Path(f"{previous}.identity").write_text(
                            json.dumps(identity), encoding="ascii", newline="\n"
                        )
                    elif private_dir is None:
                        private_dir = tempfile.TemporaryDirectory(
                            dir=final.parent, prefix=".wgse_stage_"
                        )
                        previous = Path(private_dir.name) / previous.name
                    shutil.copy2(final, previous)
                    info = final.stat()
                    if stat.S_ISREG(info.st_mode):
                        _preserve_output_permissions(final, previous, info)
            for number, index in enumerate(indexes):
                if index in owned_indexes and (index.exists() or index.is_symlink()):
                    backup = Path(f"{staged}.previous-{number}{index.suffix}")
                    retired.append((index, backup))
                    os.replace(index, backup)
            # An index the writer made as it wrote (samtools --write-index) is
            # published after the data, so a crash can leave the new data
            # unindexed but never an index beside data it does not describe.
            if before_replace is not None:
                before_replace()
            publishing_primary = True
            os.replace(staged, final)
            replaced = True
            for ext in written:
                staged_index = Path(str(staged) + ext)
                final_index = Path(str(final) + ext)
                publishing_indexes.append((staged_index, final_index))
                os.replace(staged_index, final_index)
                published.add(final_index)
            if finalize is not None:
                finalize()
        except BaseException:
            # Cancellation can arrive just after a rename returns.
            primary_moved = publishing_primary and (
                replaced or not os.path.lexists(staged)
            )
            for staged_index, final_index in reversed(publishing_indexes):
                if final_index in published or not os.path.lexists(staged_index):
                    final_index.unlink(missing_ok=True)
            if primary_moved and os.path.lexists(previous):
                os.replace(previous, final)
            elif primary_moved:
                if finalize is not None:
                    final.unlink(missing_ok=True)
                # The old data is gone, so its indexes would describe the new.
                for _, backup in retired:
                    backup.unlink(missing_ok=True)
                retired.clear()
            for index, backup in reversed(retired):
                if os.path.lexists(backup):
                    os.replace(backup, index)
            raise
        else:
            for _, backup in retired:
                backup.unlink(missing_ok=True)
    finally:
        staged.unlink(missing_ok=True)
        previous.unlink(missing_ok=True)
        if staging_directory is not None:
            Path(f"{previous}.identity").unlink(missing_ok=True)
        for index in _indexes(staged):
            index.unlink(missing_ok=True)
        if private_dir is not None:
            private_dir.cleanup()


def recover_atomic_output(final: Path, attempt: Path) -> None:
    """Restore retired indexes only if the previous primary is still in place."""
    for previous in attempt.glob("*.previous*"):
        try:
            if previous.suffix == ".identity":
                unchanged = json.loads(
                    previous.read_text(encoding="ascii")
                ) == _file_identity(final)
                staged = previous.with_suffix("").with_suffix("")
            elif previous.suffix == ".previous":
                unchanged = previous.samefile(final)
                staged = previous.with_suffix("")
            else:
                continue
        except (FileNotFoundError, ValueError):
            continue
        if not unchanged:
            continue
        for number, index in enumerate(_indexes(final)):
            backup = Path(f"{staged}.previous-{number}{index.suffix}")
            if os.path.lexists(backup) and not os.path.lexists(index):
                os.replace(backup, index)


atomic_write = _atomic_write_impl


def publication_lock(
    final: Path, *, checkpoint: Callable[[], None] | None = None, timeout: float = 30
) -> contextlib.AbstractContextManager[None]:
    """The lock cooperating publishers hold while they put a file at ``final``.

    Inside a standard output directory the temporary guard lives under
    ``manifests/``. The last publisher removes it when releasing the lock.
    """
    from wgsextract_cli.core.file_lock import exclusive_lock
    from wgsextract_cli.core.output_location import _OUTPUT_FOLDERS

    # Normalize case and Unicode for output directories on insensitive filesystems.
    name = unicodedata.normalize("NFC", final.name.casefold())
    key = hashlib.sha256(os.fsencode(name)).hexdigest()[:32]
    lock_dir = final.parent
    if lock_dir.name != "manifests" and lock_dir.name.lower() in _OUTPUT_FOLDERS:
        lock_dir = lock_dir / "manifests"
        lock_dir.mkdir(parents=True, exist_ok=True)
    return exclusive_lock(
        lock_dir / f".wgse_publish-{key}",
        timeout=timeout,
        checkpoint=checkpoint,
        transient=True,
    )


def publish_output_set(
    staged_to_final: Mapping[Path, Path],
    *,
    retire: Sequence[Path] = (),
    checkpoint: Callable[[], None] | None = None,
    finalize: Callable[[], None] | None = None,
    preflight: Callable[[], None] | None = None,
    preserve_permissions: bool = True,
    allow_empty: bool = False,
    retain_staged_on_error: bool = False,
) -> None:
    """Publish validated files staged on the destination volume.

    All destinations and obsolete companions in ``retire`` must share a
    parent. List the primary file last so it is absent while its companions
    are being replaced or removed. If supplied, ``finalize`` runs before
    backups are discarded, so its failure also rolls back the output set.
    ``preflight`` checks the whole set under that same lock, before any change.
    Pass ``preserve_permissions=False`` to keep the staging mode and ACLs.
    Pass ``allow_empty=True`` when an empty output is valid.
    Pass ``retain_staged_on_error=True`` to recover inputs for a later retry.
    """
    files = list(staged_to_final.items())
    if files:
        primary = files[-1][1]
        lock = publication_lock(primary, checkpoint=checkpoint)
        with contextlib.ExitStack() as local:
            scope = _publication_locks.get()
            (local if scope is None else scope).enter_context(lock)
            if preflight is not None:
                preflight()
            _publish_output_set(
                files,
                retire,
                primary.parent,
                checkpoint,
                finalize,
                preserve_permissions,
                allow_empty,
                retain_staged_on_error,
            )


# link() errors meaning the volume can't hard-link at all (exFAT, FAT32, some
# SMB and NFS shares), or the file has too many links. Windows reports FAT's
# ERROR_INVALID_FUNCTION as EINVAL.
_NO_HARD_LINK = frozenset(
    {
        errno.EPERM,
        errno.ENOTSUP,
        errno.EOPNOTSUPP,
        errno.ENOSYS,
        errno.EMLINK,
        errno.EINVAL,
    }
)


def _publishing_lock(
    final: Path, locked: bool = True
) -> contextlib.AbstractContextManager[None]:
    return publication_lock(final) if locked else contextlib.nullcontext()


def _pin_file(path: Path, pins: contextlib.ExitStack | None) -> BinaryIO | None:
    """Keep an inode alive through rollback's identity check, even after unlink.

    Windows needs delete sharing so the staged file can still be renamed.
    The caller closes the pin after checking identity, before rollback unlink.
    FAT/exFAT may reuse a directory-entry file ID even with this handle open.
    """
    if pins is None:
        return None
    if sys.platform == "win32":
        import msvcrt
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel.CreateFileW
        create.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        create.restype = wintypes.HANDLE
        close = kernel.CloseHandle
        close.argtypes = [wintypes.HANDLE]
        close.restype = wintypes.BOOL
        # GENERIC_READ, SHARE_READ | SHARE_WRITE | SHARE_DELETE, OPEN_EXISTING.
        handle = create(str(path), 0x80000000, 0x07, None, 3, 0, None)
        if handle == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except BaseException:
            close(handle)
            raise
    else:
        descriptor = os.open(path, os.O_RDONLY)
    try:
        stream = os.fdopen(descriptor, "rb")
    except BaseException:
        os.close(descriptor)
        raise
    return pins.enter_context(stream)


def link_new_file(
    source: PathInput,
    destination: PathInput,
    *,
    locked: bool = True,
    pins: contextlib.ExitStack | None = None,
) -> os.stat_result:
    """Publish a finished file from the temporary work as ``destination``
    only if no file has that name: FileExistsError otherwise. A hard link on
    one volume; across volumes a copy beside ``destination``, then a link. On
    a volume without hard links, the copy is renamed into place instead.
    Returns the published identity before releasing its lock. With
    ``locked=False`` the caller must already hold the publication lock.
    Rollback callers must retain ``pins`` through their identity checks."""
    final = Path(destination)
    # Every link or rename into ``final`` holds its publication lock (copies
    # happen outside it), so another run's link or locked replacement can't
    # land between a fallback's existence check and its rename.
    with _publishing_lock(final, locked):
        stream = _pin_file(Path(source), pins)
        identity = (
            os.fstat(stream.fileno()) if stream is not None else Path(source).lstat()
        )
        try:
            os.link(source, final)
        except OSError as error:
            if error.errno != errno.EXDEV and error.errno not in _NO_HARD_LINK:
                raise
            linkable = error.errno == errno.EXDEV
        else:
            return os.fstat(stream.fileno()) if stream is not None else identity
    staged = final.with_name(f".{final.name}.{uuid.uuid4().hex}.partial")
    try:
        shutil.copy2(source, staged)
        with _publishing_lock(final, locked):
            stream = _pin_file(staged, pins)
            identity = (
                os.fstat(stream.fileno()) if stream is not None else staged.lstat()
            )
            if linkable:
                try:
                    os.link(staged, final)
                except OSError as error:
                    if error.errno not in _NO_HARD_LINK:
                        raise
                else:
                    return os.fstat(stream.fileno()) if stream is not None else identity
            # Without hard links nothing both checks that a name is free and
            # fills it with a complete file in one step (macOS's RENAME_EXCL
            # is unsupported on exFAT too). Under the lock, WGS Extract runs
            # can't race each other and readers only ever see a complete
            # file, but a program that ignores the lock and creates ``final``
            # between the check and the rename has its file replaced. On
            # Windows os.rename itself refuses an existing name.
            if os.path.lexists(final):
                raise FileExistsError(
                    errno.EEXIST, os.strerror(errno.EEXIST), str(final)
                )
            os.rename(staged, final)
            return os.fstat(stream.fileno()) if stream is not None else identity
    finally:
        staged.unlink(missing_ok=True)


def rename_noreplace(source: PathInput, destination: PathInput) -> None:
    """Move atomically without replacing a name, or report unsupported operation.

    Windows rename is exclusive already. Unix needs a native flag: ordinary
    os.rename replaces an existing name. Filesystems may reject these flags.
    """
    if sys.platform == "win32":
        os.rename(source, destination)
        return
    result: int
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        rename = libc.renameat2
        rename.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        rename.restype = ctypes.c_int
        result = rename(-100, os.fsencode(source), -100, os.fsencode(destination), 1)
    elif sys.platform == "darwin" and hasattr(libc, "renamex_np"):
        rename = libc.renamex_np
        rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        rename.restype = ctypes.c_int
        result = rename(os.fsencode(source), os.fsencode(destination), 4)
    else:
        raise OSError(errno.ENOSYS, "Exclusive rename is unavailable")
    if result != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(destination))


UNSUPPORTED_RENAME_ERRORS = frozenset(
    {errno.ENOSYS, errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP}
)


def move_new_file(
    source: PathInput,
    destination: PathInput,
    *,
    locked: bool = True,
    pins: contextlib.ExitStack | None = None,
) -> os.stat_result:
    """Publish from the destination directory or a staging folder inside it.

    Prefer an exclusive native rename, including Windows os.rename. Where a
    filesystem does not support it (for example macOS exFAT), use the same
    lock-and-check guarantee as link_new_file's no-hard-link fallback: cooperating
    publishers cannot race, but an unrelated creator between check and rename
    can be replaced on Unix. Returns the published stat identity for rollback.
    With locked=False the caller must already hold the publication lock.
    Rollback callers must retain ``pins`` through their identity checks.
    """
    staged, final = Path(source), Path(destination)
    if not (
        staged.parent.samefile(final.parent)
        or staged.parent.parent.samefile(final.parent)
    ):
        raise ValueError(
            "Use the same directory as the destination or a staging folder inside it"
        )
    with _publishing_lock(final, locked):
        stream = _pin_file(staged, pins)
        identity = os.fstat(stream.fileno()) if stream is not None else staged.lstat()
        try:
            rename_noreplace(staged, final)
        except OSError as error:
            if error.errno not in UNSUPPORTED_RENAME_ERRORS:
                raise
            if os.path.lexists(final):
                raise FileExistsError(
                    errno.EEXIST, os.strerror(errno.EEXIST), str(final)
                ) from error
            os.rename(staged, final)
        # FAT/exFAT can change the file ID on rename; read the pinned file,
        # not the destination path, which another writer may have replaced.
        return os.fstat(stream.fileno()) if stream is not None else identity


def publish_new_output_set(files: Mapping[Path, Path]) -> None:
    """Publish siblings in order without ever replacing an existing path."""
    ordered = list(files.items())
    if not ordered:
        return
    temp_mod = sys.modules.get(f"{__package__}.temp_directory")
    link_fn = getattr(temp_mod, "link_new_file", link_new_file)
    primary = ordered[-1][1]
    with contextlib.ExitStack() as local:
        scope = _publication_locks.get()
        (local if scope is None else scope).enter_context(publication_lock(primary))
        published: list[tuple[Path, os.stat_result, contextlib.ExitStack]] = []
        try:
            for staged, final in ordered:
                pins = local.enter_context(contextlib.ExitStack())
                identity = link_fn(staged, final, locked=final != primary, pins=pins)
                published.append((final, identity, pins))
        except BaseException:
            for final, identity, pins in reversed(published):
                lock = (
                    publication_lock(final)
                    if final != primary
                    else contextlib.nullcontext()
                )
                with lock, contextlib.suppress(FileNotFoundError):
                    if os.path.samestat(final.lstat(), identity):
                        pins.close()
                        final.unlink()
            raise


def _preserve_output_permissions(
    final: Path, staged: Path, info: os.stat_result
) -> None:
    current = staged.stat()
    if hasattr(os, "chown") and (info.st_uid, info.st_gid) != (
        current.st_uid,
        current.st_gid,
    ):
        os.chown(staged, info.st_uid, info.st_gid)
    staged.chmod(info.st_mode & 0o777)
    get_xattr: Callable[[Path, str], bytes] | None = getattr(os, "getxattr", None)
    set_xattr: Callable[[Path, str, bytes], None] | None = getattr(os, "setxattr", None)
    remove_xattr: Callable[[Path, str], None] | None = getattr(os, "removexattr", None)
    if get_xattr is None or set_xattr is None or remove_xattr is None:
        return

    acl_name = "system.posix_acl_access"
    unsupported = {errno.ENOTSUP, errno.EOPNOTSUPP}
    absent = {getattr(errno, name, None) for name in ("ENODATA", "ENOATTR")}
    absent.discard(None)
    try:
        acl = get_xattr(final, acl_name)
    except OSError as error:
        if error.errno not in absent | unsupported:
            raise
        try:
            remove_xattr(staged, acl_name)
        except OSError as staged_error:
            if staged_error.errno not in absent | unsupported:
                raise
    else:
        # A known ACL must not be lost if copying it fails.
        set_xattr(staged, acl_name, acl)


def _publish_output_set(
    files: list[tuple[Path, Path]],
    retire: Sequence[Path],
    parent: Path,
    checkpoint: Callable[[], None] | None,
    finalize: Callable[[], None] | None,
    preserve_permissions: bool,
    allow_empty: bool,
    retain_staged_on_error: bool,
) -> None:
    sources = {final: staged for staged, final in files}
    existing: list[Path] = []
    for final in [
        *dict.fromkeys(path for path in retire if path not in sources),
        *sources,
    ]:
        staged = sources.get(final)
        if staged is not None and (
            not staged.is_file() or (not allow_empty and not staged.stat().st_size)
        ):
            raise WGSExtractError(f"Output writer did not produce a nonempty {final}")
        try:
            info = final.lstat()
        except FileNotFoundError:
            if staged is not None and final.suffix in _INDEX_EXTENSIONS:
                data = final.with_suffix("")
                staged_data = sources.get(data)
                if staged_data is not None and staged_data.is_file():
                    mode_source = (
                        data if preserve_permissions and data.is_file() else staged_data
                    )
                    # A staged variant index may already carry a retired
                    # short-name index's stricter read permissions.
                    apply_source_read_mode(
                        staged,
                        mode_source,
                        restrict_only=final.suffix in {".csi", ".tbi"},
                    )
            continue
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
            raise WGSExtractError(
                f"Cannot replace {final}: not a regular file or symlink"
            )
        if stat.S_ISLNK(info.st_mode):
            try:
                info = final.stat()
            except FileNotFoundError:
                pass
        if preserve_permissions and staged is not None and stat.S_ISREG(info.st_mode):
            _preserve_output_permissions(final, staged, info)
        existing.append(final)

    if checkpoint is not None:
        checkpoint()
    backup_dir = Path(tempfile.mkdtemp(dir=parent, prefix=".wgse_previous_"))
    retired: list[tuple[Path, Path]] = []
    publishing: list[tuple[Path, Path]] = []
    published: set[Path] = set()
    try:
        for number, final in enumerate(reversed(existing)):
            backup = backup_dir / str(number)
            retired.append((final, backup))
            final.replace(backup)
        for staged, final in files:
            publishing.append((staged, final))
            staged.replace(final)
            published.add(final)
        if finalize is not None:
            finalize()
    except BaseException:
        try:
            # Cancellation can arrive just after a rename returns.
            for staged, final in reversed(publishing):
                if not os.path.lexists(staged):
                    if retain_staged_on_error:
                        final.replace(staged)
                    else:
                        final.unlink(missing_ok=True)
                elif final in published:
                    # Another writer took the staged name: keep its file and
                    # remove the published entry, not following a link.
                    final.unlink(missing_ok=True)
            for final, backup in reversed(retired):
                if os.path.lexists(backup):
                    backup.replace(final)
        except OSError as error:
            raise WGSExtractError(
                f"Could not restore previous outputs; remaining backups are in {backup_dir}"
            ) from error
        backup_dir.rmdir()
        raise
    else:
        try:
            shutil.rmtree(backup_dir)
        except OSError as error:
            logging.warning(
                "Could not remove previous outputs in %s: %s", backup_dir, error
            )

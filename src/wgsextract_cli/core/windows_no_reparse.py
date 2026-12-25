"""Open files and folders on a local Windows drive without following links.

The walk opens the volume, then each folder relative to the handle of the one
above it, with NtCreateFile and OBJ_DONT_REPARSE. When ``retry_reparse`` is
enabled for a relative name, it can instead open the object itself and check
its reparse tag; a junction, symbolic link or other name surrogate is refused
with ELOOP, not followed. Folder handles deny delete sharing to prevent
renames and deletion, and read-only pinned walks can also deny write sharing.

Known residual risk: a local writer can turn an empty held folder into a
junction in place using FILE_WRITE_ATTRIBUTES, which share modes don't cover.
On NTFS this is limited to the last held folder while empty: the others each
hold the next one open without delete sharing.

Mounted-folder volumes use the junction tag too. If realpath does not resolve
one before the walk, configure the library via the volume's resolved path.
Network drives aren't walked: their server can resolve links itself.
"""

from __future__ import annotations

import errno
import os
import stat
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import BinaryIO, NoReturn

if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    from wgsextract_cli.core.dataless_io import OnlineOnlyError
    from wgsextract_cli.core.paths import (
        FILE_ATTRIBUTE_OFFLINE,
        FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
        FILE_ATTRIBUTE_RECALL_ON_OPEN,
        is_cloud_offline_attributes,
        is_reparse_link_tag,
    )

    class _UnicodeString(ctypes.Structure):
        _fields_ = [
            ("length", wintypes.USHORT),
            ("maximum_length", wintypes.USHORT),
            ("buffer", wintypes.LPWSTR),
        ]

    class _ObjectAttributes(ctypes.Structure):
        _fields_ = [
            ("length", wintypes.ULONG),
            ("root_directory", wintypes.HANDLE),
            ("object_name", ctypes.POINTER(_UnicodeString)),
            ("attributes", wintypes.ULONG),
            ("security_descriptor", ctypes.c_void_p),
            ("security_qos", ctypes.c_void_p),
        ]

    class _IoStatusBlock(ctypes.Structure):
        _fields_ = [
            ("status_or_pointer", ctypes.c_void_p),
            ("information", ctypes.c_size_t),
        ]

    class _FileAttributeTagInfo(ctypes.Structure):
        _fields_ = [("attributes", wintypes.DWORD), ("tag", wintypes.DWORD)]

    class _FileIdInfo(ctypes.Structure):
        _fields_ = [
            ("volume_serial_number", ctypes.c_uint64),
            ("file_id", ctypes.c_ubyte * 16),
        ]

    class _FileBasicInfo(ctypes.Structure):
        _fields_ = [
            ("created", ctypes.c_int64),
            ("accessed", ctypes.c_int64),
            ("written", ctypes.c_int64),
            ("changed", ctypes.c_int64),
            ("attributes", wintypes.DWORD),
        ]

    _ntdll = ctypes.WinDLL("ntdll")
    _create_file = _ntdll.NtCreateFile
    _create_file.argtypes = (
        ctypes.POINTER(wintypes.HANDLE),
        wintypes.ULONG,
        ctypes.POINTER(_ObjectAttributes),
        ctypes.POINTER(_IoStatusBlock),
        ctypes.c_void_p,
        wintypes.ULONG,
        wintypes.ULONG,
        wintypes.ULONG,
        wintypes.ULONG,
        ctypes.c_void_p,
        wintypes.ULONG,
    )
    _create_file.restype = wintypes.LONG
    _dos_error = _ntdll.RtlNtStatusToDosError
    _dos_error.argtypes = (wintypes.LONG,)
    _dos_error.restype = wintypes.ULONG

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _close_handle = _kernel32.CloseHandle
    _close_handle.argtypes = (wintypes.HANDLE,)
    _close_handle.restype = wintypes.BOOL
    _drive_type = _kernel32.GetDriveTypeW
    _drive_type.argtypes = (wintypes.LPCWSTR,)
    _drive_type.restype = wintypes.UINT
    _query_dos_device = _kernel32.QueryDosDeviceW
    _query_dos_device.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
    _query_dos_device.restype = wintypes.DWORD
    _file_information = _kernel32.GetFileInformationByHandleEx
    _file_information.argtypes = (
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    )
    _file_information.restype = wintypes.BOOL
    _final_path_of = _kernel32.GetFinalPathNameByHandleW
    _final_path_of.argtypes = (
        wintypes.HANDLE,
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
    )
    _final_path_of.restype = wintypes.DWORD

    _FILE_BASIC_INFO = 0
    _FILE_ATTRIBUTE_TAG_INFO = 9
    _FILE_ID_INFO = 18
    _OBJ_CASE_INSENSITIVE = 0x40
    _OBJ_DONT_REPARSE = 0x1000
    _SYNCHRONIZE = 0x100000
    _FILE_READ_DATA = 0x01
    _FILE_TRAVERSE = 0x20
    # SYNCHRONIZE alone does not participate in share checks. FILE_TRAVERSE
    # counts as read access, making the lack of FILE_SHARE_DELETE effective.
    _FOLDER_ACCESS = _SYNCHRONIZE | _FILE_TRAVERSE
    _FILE_READ_ATTRIBUTES = 0x80
    _FILE_GENERIC_READ = 0x120089
    _FILE_GENERIC_WRITE = 0x120116
    _FILE_SHARE_READ = 0x01
    _FILE_SHARE_WRITE = 0x02
    _FILE_SHARE_DELETE = 0x04
    _FILE_ATTRIBUTE_READONLY = 0x01
    _FILE_ATTRIBUTE_DIRECTORY = 0x10
    _FILE_ATTRIBUTE_NORMAL = 0x80
    _CLOUD_OFFLINE_ATTRIBUTES = (
        FILE_ATTRIBUTE_OFFLINE
        | FILE_ATTRIBUTE_RECALL_ON_OPEN
        | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS
    )
    _FILE_OPEN = 1
    _FILE_CREATE = 2
    _FILE_OPEN_IF = 3
    _FILE_DIRECTORY_FILE = 0x01
    _FILE_SYNCHRONOUS_IO_NONALERT = 0x20
    _FILE_NON_DIRECTORY_FILE = 0x40
    _FILE_OPEN_REPARSE_POINT = 0x00200000
    _STATUS_REPARSE_POINT_ENCOUNTERED = 0xC000050B
    _STATUS_STOPPED_ON_SYMLINK = 0x80000603
    _ERROR_INVALID_FUNCTION = 1
    _ERROR_NOT_SUPPORTED = 50
    _ERROR_INVALID_PARAMETER = 87
    _LOCAL_DRIVE_TYPES = {2, 3, 5, 6}  # Removable, fixed, optical, RAM disk.

    def _invalid_component(name: str) -> bool:
        return not name or name in {".", ".."} or any(sep in name for sep in "\\/:")

    def _query_file_id(handle: int, name: str) -> tuple[int, bytes]:
        """Return ``(volume_serial_number, 128-bit file_id)`` for ``handle``."""
        info = _FileIdInfo()
        if not _file_information(
            handle,
            _FILE_ID_INFO,
            ctypes.byref(info),
            ctypes.sizeof(info),
        ):
            winerror = ctypes.get_last_error()
            if winerror in (
                _ERROR_INVALID_FUNCTION,
                _ERROR_NOT_SUPPORTED,
                _ERROR_INVALID_PARAMETER,
            ):
                raise OSError(
                    errno.ENOTSUP,
                    "Cannot verify reparse target identity because this volume "
                    "does not support FileIdInfo queries; refusing unverified reopen",
                    name,
                )
            raise ctypes.WinError(winerror)
        return int(info.volume_serial_number), bytes(info.file_id)

    def _raise_nt_status(status: int, name: str) -> NoReturn:
        code = status & 0xFFFFFFFF
        if code in (_STATUS_REPARSE_POINT_ENCOUNTERED, _STATUS_STOPPED_ON_SYMLINK):
            raise OSError(errno.ELOOP, "A link or junction is on the way", name)
        raise ctypes.WinError(_dos_error(status))

    def _volume_device_root(name: str) -> str | None:
        """Root of the volume device behind a drive root (``\\??\\C:\\``), else None.

        SUBST drives and network redirectors map to a longer path that may
        itself cross a link, so only a single device name is accepted.
        """
        drive = name.removeprefix("\\??\\").removesuffix("\\")
        if name != f"\\??\\{drive}\\" or len(drive) != 2 or drive[1] != ":":
            return None
        buffer = ctypes.create_unicode_buffer(1024)
        if not _query_dos_device(drive, buffer, len(buffer)):
            return None
        # The value stops at the first string, which is the current mapping.
        device = buffer.value.removeprefix("\\Device\\")
        if buffer.value != f"\\Device\\{device}" or (
            _invalid_component(device) or ";" in device
        ):
            return None
        return f"\\Device\\{device}\\"

    def _create(
        name: str,
        parent: int | None,
        *,
        access: int,
        disposition: int,
        options: int,
        attributes: int = 0,
        sharing: int = _FILE_SHARE_READ | _FILE_SHARE_WRITE,
        ignore_case: bool = False,
        retry_reparse: bool = True,
    ) -> int:
        """Open without following links, optionally reopening hydrated non-link
        reparse points (such as OneDrive or NTFS Deduplication) for normal I/O."""
        buffer = ctypes.create_unicode_buffer(name)
        length = len(buffer) * ctypes.sizeof(ctypes.c_wchar)
        if length > 65535:
            raise OSError(errno.ENAMETOOLONG, "Path component is too long", name)
        name_string = _UnicodeString(
            length - ctypes.sizeof(ctypes.c_wchar),
            length,
            ctypes.cast(buffer, wintypes.LPWSTR),
        )
        object_attributes = _ObjectAttributes(
            ctypes.sizeof(_ObjectAttributes), parent, ctypes.pointer(name_string)
        )

        def create_handle(
            *,
            desired_access: int,
            open_disposition: int,
            create_options: int,
            share_access: int,
            dont_reparse: bool,
        ) -> tuple[int, int]:
            handle = wintypes.HANDLE()
            object_attributes.attributes = _OBJ_CASE_INSENSITIVE if ignore_case else 0
            if dont_reparse:
                object_attributes.attributes |= _OBJ_DONT_REPARSE
            status: int = _create_file(
                ctypes.byref(handle),
                desired_access,
                ctypes.byref(object_attributes),
                ctypes.byref(_IoStatusBlock()),
                None,
                attributes,
                share_access,
                open_disposition,
                create_options | _FILE_SYNCHRONOUS_IO_NONALERT,
                None,
                0,
            )
            if status < 0:
                return status, 0
            value: int | None = handle.value
            if value is None:
                raise OSError(errno.EIO, "NtCreateFile returned no handle", name)
            return status, value

        status, value = create_handle(
            desired_access=access,
            open_disposition=disposition,
            create_options=options,
            share_access=sharing,
            dont_reparse=True,
        )
        if status >= 0:
            return value
        if parent is None and status & 0xFFFFFFFF == _STATUS_REPARSE_POINT_ENCOUNTERED:
            # Windows build 17763 (Server 2019, Windows 10 1809) counts the drive
            # letter's own Object Manager link as a reparse. Open the volume device
            # it names instead, still with OBJ_DONT_REPARSE.
            device_root = _volume_device_root(name)
            if device_root is not None:
                return _create(
                    device_root,
                    None,
                    access=access,
                    disposition=disposition,
                    options=options,
                    attributes=attributes,
                    sharing=sharing,
                    ignore_case=ignore_case,
                    retry_reparse=retry_reparse,
                )
        # Only a single name relative to an already-open parent is eligible:
        # FILE_OPEN_REPARSE_POINT protects the final component, not ancestors.
        # Exclusive creation (O_CREAT|O_EXCL -> _FILE_CREATE) must never retry
        # an existing reparse point as _FILE_OPEN.
        retry = (
            retry_reparse
            and parent is not None
            and disposition != _FILE_CREATE
            and (status & 0xFFFFFFFF == _STATUS_REPARSE_POINT_ENCOUNTERED)
        )
        if not retry:
            _raise_nt_status(status, name)

        # Open a probe handle with FILE_OPEN_REPARSE_POINT to inspect the tag
        # and cloud attributes without hydrating placeholders or following links.
        # Denying FILE_SHARE_DELETE with read/traverse access prevents renaming
        # or deleting the entry while we reopen it for normal minifilter I/O.
        is_dir_request = bool(options & _FILE_DIRECTORY_FILE)
        probe_access = (
            _SYNCHRONIZE
            | _FILE_READ_ATTRIBUTES
            | (_FILE_TRAVERSE if is_dir_request else _FILE_READ_DATA)
        )
        probe_status, probe = create_handle(
            desired_access=probe_access,
            open_disposition=_FILE_OPEN,
            create_options=options | _FILE_OPEN_REPARSE_POINT,
            share_access=sharing & ~_FILE_SHARE_DELETE,
            dont_reparse=False,
        )
        if probe_status < 0:
            _raise_nt_status(probe_status, name)
        try:
            info = _FileAttributeTagInfo()
            if not _file_information(
                probe,
                _FILE_ATTRIBUTE_TAG_INFO,
                ctypes.byref(info),
                ctypes.sizeof(info),
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            if info.attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT and (
                is_reparse_link_tag(info.tag)
            ):
                raise OSError(errno.ELOOP, "A link or junction is on the way", name)
            if (
                not is_dir_request
                and not (info.attributes & _FILE_ATTRIBUTE_DIRECTORY)
                and (info.attributes & _CLOUD_OFFLINE_ATTRIBUTES)
            ):
                raise OSError(
                    errno.EDEADLK,
                    "Online-only cloud file is not available locally",
                    name,
                )
            probe_id = _query_file_id(probe, name)

            # Reopen without FILE_OPEN_REPARSE_POINT so reads and writes go
            # through the owning minifilter (cldflt/dedup) instead of raw stubs,
            # while holding the probe handle open and confirming FileIdInfo matches.
            reopen_status, reopened = create_handle(
                desired_access=access,
                open_disposition=_FILE_OPEN,
                create_options=options,
                share_access=sharing,
                dont_reparse=False,
            )
            if reopen_status < 0:
                _raise_nt_status(reopen_status, name)
            try:
                if _query_file_id(reopened, name) != probe_id:
                    raise OSError(
                        errno.ELOOP,
                        "Path changed during reparse check",
                        name,
                    )
            except BaseException:
                _close_handle(reopened)
                raise
            return reopened
        finally:
            _close_handle(probe)

    def _drive_anchor(path: Path) -> str | None:
        """``C:\\`` for a path on a drive letter, else None."""
        anchor = path.anchor.removeprefix("\\\\?\\")
        if len(anchor) == 3 and anchor[0].isalpha() and anchor[1:] == ":\\":
            return anchor
        return None

    def on_local_drive(path: Path) -> bool:
        """Whether ``path`` is on a local drive the walk can open."""
        anchor = _drive_anchor(path)
        return anchor is not None and _drive_type(anchor) in _LOCAL_DRIVE_TYPES

    def windows_change_time_fd(fd: int) -> int | None:
        """Return the opened descriptor's Windows change time, or None if unavailable."""
        info = _FileBasicInfo()
        try:
            handle = msvcrt.get_osfhandle(fd)
        except OSError:
            return None
        if not _file_information(
            handle,
            _FILE_BASIC_INFO,
            ctypes.byref(info),
            ctypes.sizeof(info),
        ):
            return None
        changed = int(info.changed)
        return changed if changed > 0 else None

    def close_handles(handles: list[int]) -> None:
        while handles:
            _close_handle(handles.pop())

    def final_path(fd: int) -> str:
        """The path the opened file descriptor has, after every junction and link."""
        handle = msvcrt.get_osfhandle(fd)
        size = 512
        while True:
            buffer = ctypes.create_unicode_buffer(size)
            length = _final_path_of(handle, buffer, size, 0)
            if length == 0:
                raise ctypes.WinError(ctypes.get_last_error())
            if length < size:
                return buffer.value
            size = length

    def windows_change_time(file: BinaryIO) -> int:
        """Return the opened file's Windows change time, not its creation time."""
        info = _FileBasicInfo()
        if not _file_information(
            msvcrt.get_osfhandle(file.fileno()),
            _FILE_BASIC_INFO,
            ctypes.byref(info),
            ctypes.sizeof(info),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        return int(info.changed)

    def open_folders(path: Path, *, create_last: bool = False) -> list[int]:
        """Handles for the volume and every folder of ``path``, outermost first.

        ``path`` must be resolved: its components are opened case-sensitively.
        With ``create_last`` its last folder is created if missing.
        """
        anchor = _drive_anchor(path)
        if anchor is None:
            raise OSError(errno.EINVAL, "Not on a drive letter", str(path))
        parts = path.parts[1:]
        if any(_invalid_component(part) for part in parts):
            raise OSError(errno.EINVAL, "Invalid path component", str(path))
        handles: list[int] = []
        try:
            handles.append(
                _create(
                    "\\??\\" + anchor,
                    None,
                    access=_FOLDER_ACCESS,
                    disposition=_FILE_OPEN,
                    options=_FILE_DIRECTORY_FILE,
                    ignore_case=True,
                )
            )
            for index, part in enumerate(parts):
                last = index == len(parts) - 1
                handles.append(
                    _create(
                        part,
                        handles[-1],
                        access=_FOLDER_ACCESS,
                        disposition=_FILE_OPEN_IF
                        if create_last and last
                        else _FILE_OPEN,
                        options=_FILE_DIRECTORY_FILE,
                    )
                )
        except BaseException:
            close_handles(handles)
            raise
        return handles

    def open_file(folder: int, name: str, flags: int, mode: int = 0o666) -> int:
        """Open ``name`` in the held ``folder`` as a C runtime descriptor.

        ``flags`` are :func:`os.open` flags; O_CREAT with ``mode`` lacking the
        owner write bit creates a read-only file, as :func:`os.open` does.
        """
        if _invalid_component(name):
            raise OSError(errno.EINVAL, "Not a single file name", name)
        access_mode = flags & (os.O_RDONLY | os.O_WRONLY | os.O_RDWR)
        access = _SYNCHRONIZE | _FILE_READ_ATTRIBUTES
        if access_mode != os.O_WRONLY:
            access |= _FILE_GENERIC_READ
        if access_mode != os.O_RDONLY:
            access |= _FILE_GENERIC_WRITE
        creating = bool(flags & os.O_CREAT)
        truncating = bool(flags & os.O_TRUNC)
        if creating and flags & os.O_EXCL:
            disposition = _FILE_CREATE
        else:
            disposition = _FILE_OPEN_IF if creating else _FILE_OPEN
        handle = _create(
            name,
            folder,
            access=access,
            disposition=disposition,
            options=_FILE_NON_DIRECTORY_FILE,
            attributes=(
                _FILE_ATTRIBUTE_NORMAL if mode & 0o200 else _FILE_ATTRIBUTE_READONLY
            ),
            ignore_case=True,
        )
        try:
            fd = msvcrt.open_osfhandle(
                handle, os.O_BINARY | (flags & (os.O_APPEND | os.O_WRONLY | os.O_RDWR))
            )
        except BaseException:
            _close_handle(handle)
            raise
        # Do not truncate a reparse object before checking its tag.
        try:
            if truncating:
                os.ftruncate(fd, 0)
        except BaseException:
            os.close(fd)
            raise
        return fd

    @contextmanager
    def windows_directory(
        root: Path, parts: tuple[str, ...], *, pin: bool = False
    ) -> Iterator[int]:
        """Hold the no-reparse handle chain from ``root`` to ``parts`` open."""
        anchor = _drive_anchor(root)
        if anchor is None or _drive_type(anchor) not in _LOCAL_DRIVE_TYPES:
            raise ValueError("Files must be on a local drive.")
        if any(_invalid_component(part) for part in (*root.parts[1:], *parts)):
            raise ValueError("Invalid directory path component.")
        sharing = _FILE_SHARE_READ if pin else _FILE_SHARE_READ | _FILE_SHARE_WRITE
        with ExitStack() as stack:
            parent = _create(
                "\\??\\" + anchor,
                None,
                access=_FOLDER_ACCESS,
                disposition=_FILE_OPEN,
                options=_FILE_DIRECTORY_FILE,
                sharing=sharing,
                ignore_case=True,
                retry_reparse=False,
            )
            stack.callback(_close_handle, parent)
            for index, part in enumerate((*root.parts[1:], *parts), start=1):
                parent = _create(
                    part,
                    parent,
                    access=_FOLDER_ACCESS,
                    disposition=_FILE_OPEN,
                    options=_FILE_DIRECTORY_FILE,
                    sharing=sharing,
                    ignore_case=index >= len(root.parts),
                    retry_reparse=False,
                )
                stack.callback(_close_handle, parent)
            yield parent

    def verify_windows_anchored_dir(root: Path, *, allow_missing: bool = False) -> None:
        """Verify every existing component of ``root`` is a non-link directory."""
        anchor = _drive_anchor(root)
        if anchor is None or _drive_type(anchor) not in _LOCAL_DRIVE_TYPES:
            raise ValueError("Files must be on a local drive.")
        parts = root.parts[1:]
        if any(_invalid_component(part) for part in parts):
            raise ValueError("Invalid directory path component.")
        sharing = _FILE_SHARE_READ | _FILE_SHARE_WRITE
        with ExitStack() as stack:
            parent = _create(
                "\\??\\" + anchor,
                None,
                access=_FOLDER_ACCESS,
                disposition=_FILE_OPEN,
                options=_FILE_DIRECTORY_FILE,
                sharing=sharing,
                ignore_case=True,
                retry_reparse=False,
            )
            stack.callback(_close_handle, parent)
            for part in parts:
                try:
                    parent = _create(
                        part,
                        parent,
                        access=_FOLDER_ACCESS,
                        disposition=_FILE_OPEN,
                        options=_FILE_DIRECTORY_FILE,
                        sharing=sharing,
                        ignore_case=False,
                        retry_reparse=False,
                    )
                except FileNotFoundError:
                    if allow_missing:
                        return
                    raise
                stack.callback(_close_handle, parent)

    def _check_not_offline(parent: int, name: str, full_path: Path) -> None:
        """Inspect attributes relative to ``parent`` without triggering cloud recall."""
        meta = _create(
            name,
            parent,
            access=_SYNCHRONIZE | _FILE_READ_ATTRIBUTES,
            disposition=_FILE_OPEN,
            options=_FILE_NON_DIRECTORY_FILE,
            sharing=_FILE_SHARE_READ | _FILE_SHARE_WRITE | _FILE_SHARE_DELETE,
            ignore_case=True,
            retry_reparse=True,
        )
        try:
            info = _FileBasicInfo()
            if not _file_information(
                meta,
                _FILE_BASIC_INFO,
                ctypes.byref(info),
                ctypes.sizeof(info),
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            if is_cloud_offline_attributes(int(info.attributes)):
                raise OnlineOnlyError(full_path)
        finally:
            _close_handle(meta)

    @contextmanager
    def open_windows_viewer(
        root: Path,
        parts: tuple[str, ...],
        *,
        share_write: bool = False,
        share_delete: bool = False,
        check_offline: bool = False,
    ) -> Iterator[BinaryIO]:
        """Open a regular read-only file under ``root`` without following links."""
        if not parts or any(_invalid_component(part) for part in parts):
            raise ValueError(
                "Viewer paths must name a file, not a directory or stream."
            )
        sharing = _FILE_SHARE_READ
        if share_write:
            sharing |= _FILE_SHARE_WRITE
        if share_delete:
            sharing |= _FILE_SHARE_DELETE
        with windows_directory(root, parts[:-1]) as parent:
            target = root.joinpath(*parts)
            if check_offline:
                _check_not_offline(parent, parts[-1], target)
            sys.audit("open", str(target), "rb", os.O_RDONLY)
            handle = _create(
                parts[-1],
                parent,
                access=_SYNCHRONIZE | _FILE_READ_DATA | _FILE_READ_ATTRIBUTES,
                disposition=_FILE_OPEN,
                options=_FILE_NON_DIRECTORY_FILE,
                sharing=sharing,
                ignore_case=True,
                retry_reparse=False,
            )
            try:
                descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
            except BaseException:
                _close_handle(handle)
                raise
            try:
                file = os.fdopen(descriptor, "rb")
            except BaseException:
                os.close(descriptor)
                raise
            with file:
                yield file

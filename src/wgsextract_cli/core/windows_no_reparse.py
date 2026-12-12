"""Open files on a local Windows drive without following links.

The walk opens the volume, then each folder relative to the handle of the one
above it, with NtCreateFile and OBJ_DONT_REPARSE. For a reparse point at a
relative name, it can instead open the object itself and check its tag. A
junction, symbolic link or other name surrogate is refused with ELOOP, not
followed. Files are opened the same way relative to the last folder. Folder
handles deny delete sharing to prevent renames and deletion.

Known residual risk: a local writer can turn an empty held folder into a
junction in place using FILE_WRITE_ATTRIBUTES, which share modes don't cover.
On NTFS this is limited to the last held folder while empty: the others each
hold the next one open without delete sharing. Denying write sharing wouldn't
close this, and would make renames into the held folders fail.

Mounted-folder volumes use the junction tag too. If realpath does not resolve
one before the walk, configure the library via the volume's resolved path.
Network drives aren't walked: their server can resolve links itself.
``server/_viewer_windows.py`` has the read-only walk this one follows.
"""

from __future__ import annotations

import errno
import os
import stat
import sys
from pathlib import Path

if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    from wgsextract_cli.core.paths import is_reparse_link_tag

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

    _file_information = _kernel32.GetFileInformationByHandleEx
    _file_information.argtypes = (
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    )
    _file_information.restype = wintypes.BOOL

    _FILE_BASIC_INFO = 0
    _FILE_ATTRIBUTE_TAG_INFO = 9
    _OBJ_CASE_INSENSITIVE = 0x40
    _OBJ_DONT_REPARSE = 0x1000
    _SYNCHRONIZE = 0x100000
    _FILE_TRAVERSE = 0x20
    # SYNCHRONIZE alone does not participate in share checks. FILE_TRAVERSE
    # counts as read access, making the lack of FILE_SHARE_DELETE effective.
    _FOLDER_ACCESS = _SYNCHRONIZE | _FILE_TRAVERSE
    _FILE_READ_ATTRIBUTES = 0x80
    _FILE_GENERIC_READ = 0x120089
    _FILE_GENERIC_WRITE = 0x120116
    _FILE_SHARE_READ = 0x01
    _FILE_SHARE_WRITE = 0x02
    _FILE_ATTRIBUTE_READONLY = 0x01
    _FILE_ATTRIBUTE_NORMAL = 0x80
    _FILE_OPEN = 1
    _FILE_CREATE = 2
    _FILE_OPEN_IF = 3
    _FILE_DIRECTORY_FILE = 0x01
    _FILE_SYNCHRONOUS_IO_NONALERT = 0x20
    _FILE_NON_DIRECTORY_FILE = 0x40
    _FILE_OPEN_REPARSE_POINT = 0x00200000
    _STATUS_REPARSE_POINT_ENCOUNTERED = 0xC000050B
    _STATUS_STOPPED_ON_SYMLINK = 0x80000603
    _LOCAL_DRIVE_TYPES = {2, 3, 5, 6}  # Removable, fixed, optical, RAM disk.

    def _create(
        name: str,
        parent: int | None,
        *,
        access: int,
        disposition: int,
        options: int,
        attributes: int = 0,
        ignore_case: bool = False,
    ) -> int:
        """Open without following links, including when checking a reparse tag."""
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
        handle = wintypes.HANDLE()

        def create(*, reparse: bool) -> int:
            object_attributes.attributes = _OBJ_CASE_INSENSITIVE if ignore_case else 0
            desired_access = access
            create_options = options | _FILE_SYNCHRONOUS_IO_NONALERT
            if reparse:
                desired_access |= _FILE_READ_ATTRIBUTES
                create_options |= _FILE_OPEN_REPARSE_POINT
            else:
                object_attributes.attributes |= _OBJ_DONT_REPARSE
            status: int = _create_file(
                ctypes.byref(handle),
                desired_access,
                ctypes.byref(object_attributes),
                ctypes.byref(_IoStatusBlock()),
                None,
                attributes,
                _FILE_SHARE_READ | _FILE_SHARE_WRITE,
                disposition,
                create_options,
                None,
                0,
            )
            return status

        status = create(reparse=False)
        # Only a single name relative to an already-open parent is eligible:
        # FILE_OPEN_REPARSE_POINT protects the final component, not ancestors.
        retry = parent is not None and (
            status & 0xFFFFFFFF == _STATUS_REPARSE_POINT_ENCOUNTERED
        )
        if retry:
            status = create(reparse=True)
        if status < 0:
            code = status & 0xFFFFFFFF
            if code in (_STATUS_REPARSE_POINT_ENCOUNTERED, _STATUS_STOPPED_ON_SYMLINK):
                raise OSError(errno.ELOOP, "A link or junction is on the way", name)
            raise ctypes.WinError(_dos_error(status))
        value: int | None = handle.value
        if value is None:
            raise OSError(errno.EIO, "NtCreateFile returned no handle", name)
        if retry:
            # Check and use the same handle. Reopening by name after checking
            # the tag could follow a link inserted in the meantime.
            try:
                info = _FileAttributeTagInfo()
                if not _file_information(
                    value,
                    _FILE_ATTRIBUTE_TAG_INFO,
                    ctypes.byref(info),
                    ctypes.sizeof(info),
                ):
                    raise ctypes.WinError(ctypes.get_last_error())
                if info.attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT and (
                    is_reparse_link_tag(info.tag)
                ):
                    raise OSError(errno.ELOOP, "A link or junction is on the way", name)
            except BaseException:
                _close_handle(value)
                raise
        return value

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

    def windows_change_time(fd: int) -> int | None:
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

    def open_folders(path: Path, *, create_last: bool = False) -> list[int]:
        """Handles for the volume and every folder of ``path``, outermost first.

        ``path`` must be resolved: its components are opened case-sensitively.
        With ``create_last`` its last folder is created if missing.
        """
        anchor = _drive_anchor(path)
        if anchor is None:
            raise OSError(errno.EINVAL, "Not on a drive letter", str(path))
        parts = path.parts[1:]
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
        if not name or any(sep in name for sep in "\\/:"):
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

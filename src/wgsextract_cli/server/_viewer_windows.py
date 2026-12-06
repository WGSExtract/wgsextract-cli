"""Handle-relative viewer opens on native Windows."""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import BinaryIO

if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes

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

    class _FileBasicInfo(ctypes.Structure):
        _fields_ = [
            ("created", ctypes.c_int64),
            ("accessed", ctypes.c_int64),
            ("written", ctypes.c_int64),
            ("changed", ctypes.c_int64),
            ("attributes", wintypes.DWORD),
        ]

    _ntdll = ctypes.WinDLL("ntdll")
    _open_file = _ntdll.NtOpenFile
    _open_file.argtypes = (
        ctypes.POINTER(wintypes.HANDLE),
        wintypes.ULONG,
        ctypes.POINTER(_ObjectAttributes),
        ctypes.POINTER(_IoStatusBlock),
        wintypes.ULONG,
        wintypes.ULONG,
    )
    _open_file.restype = wintypes.LONG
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
        ctypes.POINTER(_FileBasicInfo),
        wintypes.DWORD,
    )
    _file_information.restype = wintypes.BOOL

    _FILE_BASIC_INFO = 0
    _OBJ_CASE_INSENSITIVE = 0x40
    _OBJ_DONT_REPARSE = 0x1000
    _SYNCHRONIZE = 0x100000
    _FILE_TRAVERSE = 0x20
    _FILE_READ_DATA = 0x01
    _FILE_READ_ATTRIBUTES = 0x80
    _FILE_SHARE_READ = 0x01
    _FILE_SHARE_WRITE = 0x02
    _FILE_SHARE_DELETE = 0x04
    _FILE_DIRECTORY_FILE = 0x01
    _FILE_NON_DIRECTORY_FILE = 0x40
    _FILE_SYNCHRONOUS_IO_NONALERT = 0x20
    _LOCAL_DRIVE_TYPES = {2, 3, 5, 6}  # Removable, fixed, optical, RAM disk.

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

    def _open(
        name: str,
        parent: int | None,
        *,
        directory: bool,
        ignore_case: bool = False,
        pin: bool = False,
        share_write: bool = False,
        share_delete: bool = False,
    ) -> int:
        buffer = ctypes.create_unicode_buffer(name)
        length = len(buffer) * ctypes.sizeof(ctypes.c_wchar)
        if length > 65535:
            raise ValueError("Viewer path component is too long.")
        name_string = _UnicodeString(
            length - ctypes.sizeof(ctypes.c_wchar),
            length,
            ctypes.cast(buffer, wintypes.LPWSTR),
        )
        attributes = _ObjectAttributes(
            ctypes.sizeof(_ObjectAttributes),
            parent,
            ctypes.pointer(name_string),
            _OBJ_DONT_REPARSE | (_OBJ_CASE_INSENSITIVE if ignore_case else 0),
        )
        handle = wintypes.HANDLE()
        access = _SYNCHRONIZE | (
            _FILE_TRAVERSE if directory else _FILE_READ_DATA | _FILE_READ_ATTRIBUTES
        )
        options = _FILE_SYNCHRONOUS_IO_NONALERT | (
            _FILE_DIRECTORY_FILE if directory else _FILE_NON_DIRECTORY_FILE
        )
        # Windows can defer the write timestamp until the writer closes.
        sharing = (
            _FILE_SHARE_READ | _FILE_SHARE_WRITE
            if share_write or (directory and not pin)
            else _FILE_SHARE_READ
        )
        if share_delete and not directory:
            sharing |= _FILE_SHARE_DELETE
        status = _open_file(
            ctypes.byref(handle),
            access,
            ctypes.byref(attributes),
            ctypes.byref(_IoStatusBlock()),
            sharing,
            options,
        )
        if status < 0:
            raise ctypes.WinError(_dos_error(status))
        value: int | None = handle.value
        if value is None:
            raise OSError("Native viewer open returned no handle.")
        return value

    @contextmanager
    def windows_directory(
        root: Path, parts: tuple[str, ...], *, pin: bool = False
    ) -> Iterator[int]:
        if _drive_type(root.anchor) not in _LOCAL_DRIVE_TYPES:
            raise ValueError("Files must be on a local drive.")
        with ExitStack() as stack:
            # Walk from the volume with no reparse traversal and no delete sharing.
            parent = _open(
                "\\??\\" + root.anchor, None, directory=True, ignore_case=True, pin=pin
            )
            stack.callback(_close_handle, parent)
            for index, part in enumerate((*root.parts[1:], *parts), start=1):
                parent = _open(
                    part,
                    parent,
                    directory=True,
                    ignore_case=index >= len(root.parts),
                    pin=pin,
                )
                stack.callback(_close_handle, parent)
            yield parent

    @contextmanager
    def open_windows_viewer(
        root: Path,
        parts: tuple[str, ...],
        *,
        share_write: bool = False,
        share_delete: bool = False,
    ) -> Iterator[BinaryIO]:
        if not parts or any(":" in part for part in parts):
            raise ValueError(
                "Viewer paths must name a file, not a directory or stream."
            )
        with windows_directory(root, parts[:-1]) as parent:
            handle = _open(
                parts[-1],
                parent,
                directory=False,
                ignore_case=True,
                share_write=share_write,
                share_delete=share_delete,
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

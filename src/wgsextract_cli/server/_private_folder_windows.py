"""Owner-only folders on native Windows, for the output-deletion quarantine.

A quarantine folder is created with a protected DACL that grants only the
current user, so it inherits nothing from the output folder, and is then
checked by comparing its owner and DACL with that descriptor (#2252).
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

WindowsFolderAccess = Literal["private", "foreign", "shared"]


def _owner_and_dacl(sddl: str) -> tuple[str, str]:
    owner, has_dacl, dacl = sddl.partition("D:")
    return owner.removeprefix("O:") if owner.startswith("O:") else "", (
        dacl if has_dacl else ""
    )


def classify_windows_folder(actual: str, expected: str) -> WindowsFolderAccess:
    """Compare a folder's owner-and-DACL SDDL with the owner-only one expected.

    Both strings come from the same Windows conversion, so SIDs are spelled
    alike. The DACL must be protected (``P``) and hold exactly the expected
    entries; Windows may add the auto-inheritance flags ``AI`` and ``AR``,
    which pass nothing on while the DACL is protected. A missing owner, as on
    a filesystem without permissions, counts as another owner.
    """
    owner, dacl = _owner_and_dacl(actual)
    expected_owner, expected_dacl = _owner_and_dacl(expected)
    if not owner or owner != expected_owner:
        return "foreign"
    flags, _, entries = dacl.partition("(")
    expected_entries = expected_dacl.partition("(")[2]
    protected = flags.replace("AI", "").replace("AR", "") == "P"
    return "private" if protected and entries == expected_entries else "shared"


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    class _SecurityAttributes(ctypes.Structure):
        _fields_ = [
            ("length", wintypes.DWORD),
            ("descriptor", ctypes.c_void_p),
            ("inherit", wintypes.BOOL),
        ]

    class _SidAndAttributes(ctypes.Structure):
        _fields_ = [("sid", ctypes.c_void_p), ("attributes", wintypes.DWORD)]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    _local_free = _kernel32.LocalFree
    _local_free.argtypes = (ctypes.c_void_p,)
    _local_free.restype = ctypes.c_void_p
    _current_process = _kernel32.GetCurrentProcess
    _current_process.argtypes = ()
    _current_process.restype = wintypes.HANDLE
    _close_handle = _kernel32.CloseHandle
    _close_handle.argtypes = (wintypes.HANDLE,)
    _close_handle.restype = wintypes.BOOL
    _create_directory = _kernel32.CreateDirectoryW
    _create_directory.argtypes = (
        wintypes.LPCWSTR,
        ctypes.POINTER(_SecurityAttributes),
    )
    _create_directory.restype = wintypes.BOOL

    _open_process_token = _advapi32.OpenProcessToken
    _open_process_token.argtypes = (
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    )
    _open_process_token.restype = wintypes.BOOL
    _token_information = _advapi32.GetTokenInformation
    _token_information.argtypes = (
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    )
    _token_information.restype = wintypes.BOOL
    _sid_to_string = _advapi32.ConvertSidToStringSidW
    _sid_to_string.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))
    _sid_to_string.restype = wintypes.BOOL
    _string_to_descriptor = (
        _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW
    )
    _string_to_descriptor.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.ULONG),
    )
    _string_to_descriptor.restype = wintypes.BOOL
    _descriptor_to_string = (
        _advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW
    )
    _descriptor_to_string.argtypes = (
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.ULONG),
    )
    _descriptor_to_string.restype = wintypes.BOOL
    _named_security_info = _advapi32.GetNamedSecurityInfoW
    _named_security_info.argtypes = (
        wintypes.LPCWSTR,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    )
    _named_security_info.restype = wintypes.DWORD

    _TOKEN_QUERY = 0x0008
    _TOKEN_USER = 1
    _SE_FILE_OBJECT = 1
    _SDDL_REVISION_1 = 1
    _OWNER_SECURITY_INFORMATION = 0x1
    _DACL_SECURITY_INFORMATION = 0x4

    def _check(succeeded: int) -> None:
        if not succeeded:
            raise ctypes.WinError(ctypes.get_last_error())

    def _take_string(pointer: ctypes.c_void_p) -> str:
        """Copy and free a string Windows allocated with LocalAlloc."""
        try:
            if pointer.value is None:
                raise OSError("Windows returned no security string.")
            return ctypes.wstring_at(pointer.value)
        finally:
            _local_free(pointer)

    def _current_user_sid() -> str:
        token = wintypes.HANDLE()
        _check(
            _open_process_token(_current_process(), _TOKEN_QUERY, ctypes.byref(token))
        )
        try:
            size = wintypes.DWORD()
            # The first call only reports the size it needs.
            _token_information(token, _TOKEN_USER, None, 0, ctypes.byref(size))
            buffer = ctypes.create_string_buffer(size.value)
            _check(
                _token_information(token, _TOKEN_USER, buffer, size, ctypes.byref(size))
            )
            user = _SidAndAttributes.from_buffer(buffer)
            text = ctypes.c_void_p()
            _check(_sid_to_string(user.sid, ctypes.byref(text)))
            return _take_string(text)
        finally:
            _close_handle(token)

    @contextmanager
    def _owner_only_descriptor() -> Iterator[ctypes.c_void_p]:
        """Owned by the current user, full control for them alone, inherits nothing."""
        user = _current_user_sid()
        descriptor = ctypes.c_void_p()
        _check(
            _string_to_descriptor(
                f"O:{user}D:P(A;OICI;FA;;;{user})",
                _SDDL_REVISION_1,
                ctypes.byref(descriptor),
                None,
            )
        )
        try:
            yield descriptor
        finally:
            _local_free(descriptor)

    def _descriptor_sddl(descriptor: ctypes.c_void_p) -> str:
        text = ctypes.c_void_p()
        _check(
            _descriptor_to_string(
                descriptor,
                _SDDL_REVISION_1,
                _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION,
                ctypes.byref(text),
                None,
            )
        )
        return _take_string(text)

    def create_owner_only_folder(path: Path) -> None:
        """Create ``path`` with the owner-only descriptor.

        Raises FileExistsError when ``path`` exists. A filesystem without
        permissions ignores the descriptor; ``windows_folder_access`` then
        reports the folder as not private.
        """
        with _owner_only_descriptor() as descriptor:
            attributes = _SecurityAttributes(
                ctypes.sizeof(_SecurityAttributes), descriptor, False
            )
            _check(_create_directory(str(path), ctypes.byref(attributes)))

    def windows_folder_access(path: Path) -> WindowsFolderAccess:
        """Classify ``path``'s owner and DACL; the caller holds it open."""
        with _owner_only_descriptor() as expected:
            expected_sddl = _descriptor_sddl(expected)
        actual = ctypes.c_void_p()
        error = _named_security_info(
            str(path),
            _SE_FILE_OBJECT,
            _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION,
            None,
            None,
            None,
            None,
            ctypes.byref(actual),
        )
        if error:
            raise ctypes.WinError(error)
        try:
            actual_sddl = _descriptor_sddl(actual)
        finally:
            _local_free(actual)
        return classify_windows_folder(actual_sddl, expected_sddl)

"""Extended ACLs on macOS folders, for the output-deletion quarantine.

A macOS folder can inherit ACL entries from its parent that let other users
change it whatever its mode, and ``fchmod`` leaves them in place (#2374). A
quarantine folder is judged from its ACL as well as its mode: one that
already existed is refused while an entry lets another principal change it,
and otherwise its entries are removed, as ``chmod -N`` does.
"""

from __future__ import annotations

import sys
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

MacFolderAcl = Literal["private", "shared", "unrestricted"]

# <sys/acl.h>
_ACL_EXTENDED_ALLOW = 1
_ACL_ADD_FILE = 1 << 2
_ACL_DELETE = 1 << 4
_ACL_ADD_SUBDIRECTORY = 1 << 5
_ACL_DELETE_CHILD = 1 << 6
_ACL_WRITE_ATTRIBUTES = 1 << 8
_ACL_WRITE_EXTATTRIBUTES = 1 << 10
_ACL_WRITE_SECURITY = 1 << 12
_ACL_CHANGE_OWNER = 1 << 13
# Permissions that let a principal change a folder, what it holds, or its ACL.
_ACL_CHANGE_PERMISSIONS = (
    _ACL_ADD_FILE
    | _ACL_DELETE
    | _ACL_ADD_SUBDIRECTORY
    | _ACL_DELETE_CHILD
    | _ACL_WRITE_ATTRIBUTES
    | _ACL_WRITE_EXTATTRIBUTES
    | _ACL_WRITE_SECURITY
    | _ACL_CHANGE_OWNER
)


@dataclass(frozen=True)
class AclEntry:
    """One extended ACL entry: allow or deny, its principal's UUID and mask."""

    tag: int
    principal: bytes
    permissions: int


def others_can_change(entries: Iterable[AclEntry], user: bytes) -> bool:
    """True when an allow entry for a principal other than ``user`` grants change.

    A group, ``everyone`` included, counts as another principal even when
    ``user`` belongs to it.
    """
    return any(
        entry.tag == _ACL_EXTENDED_ALLOW
        and entry.principal != user
        and entry.permissions & _ACL_CHANGE_PERMISSIONS
        for entry in entries
    )


if sys.platform == "darwin":
    import ctypes
    import errno
    import os

    _ACL_TYPE_EXTENDED = 0x00000100
    _ACL_FIRST_ENTRY = 0
    _ACL_NEXT_ENTRY = -1

    _system = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)

    _acl_get_fd_np = _system.acl_get_fd_np
    _acl_get_fd_np.argtypes = (ctypes.c_int, ctypes.c_int)
    _acl_get_fd_np.restype = ctypes.c_void_p
    _acl_set_fd_np = _system.acl_set_fd_np
    _acl_set_fd_np.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_int)
    _acl_set_fd_np.restype = ctypes.c_int
    _acl_init = _system.acl_init
    _acl_init.argtypes = (ctypes.c_int,)
    _acl_init.restype = ctypes.c_void_p
    _acl_free = _system.acl_free
    _acl_free.argtypes = (ctypes.c_void_p,)
    _acl_free.restype = ctypes.c_int
    _acl_get_entry = _system.acl_get_entry
    _acl_get_entry.argtypes = (
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_void_p),
    )
    _acl_get_entry.restype = ctypes.c_int
    _acl_get_tag_type = _system.acl_get_tag_type
    _acl_get_tag_type.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_int))
    _acl_get_tag_type.restype = ctypes.c_int
    _acl_get_qualifier = _system.acl_get_qualifier
    _acl_get_qualifier.argtypes = (ctypes.c_void_p,)
    _acl_get_qualifier.restype = ctypes.c_void_p
    _acl_get_permset_mask_np = _system.acl_get_permset_mask_np
    _acl_get_permset_mask_np.argtypes = (
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint64),
    )
    _acl_get_permset_mask_np.restype = ctypes.c_int
    _mbr_uid_to_uuid = _system.mbr_uid_to_uuid
    _mbr_uid_to_uuid.argtypes = (ctypes.c_uint32, ctypes.c_char_p)
    _mbr_uid_to_uuid.restype = ctypes.c_int

    def _raise_errno() -> None:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))

    def _check(result: int) -> None:
        if result != 0:
            _raise_errno()

    def _read_entry(entry: ctypes.c_void_p) -> AclEntry:
        tag = ctypes.c_int()
        _check(_acl_get_tag_type(entry, ctypes.byref(tag)))
        mask = ctypes.c_uint64()
        _check(_acl_get_permset_mask_np(entry, ctypes.byref(mask)))
        qualifier = _acl_get_qualifier(entry)
        if not qualifier:
            _raise_errno()
        try:
            principal = ctypes.string_at(qualifier, 16)
        finally:
            _acl_free(qualifier)
        return AclEntry(tag.value, principal, mask.value)

    def folder_acl(descriptor: int) -> list[AclEntry]:
        """The extended ACL entries of the folder open as ``descriptor``.

        A folder without an ACL, or on a filesystem without ACLs, has none.
        """
        acl = _acl_get_fd_np(descriptor, _ACL_TYPE_EXTENDED)
        if not acl:
            code = ctypes.get_errno()
            if code in (errno.ENOENT, errno.ENOTSUP, errno.EOPNOTSUPP):
                return []
            raise OSError(code, os.strerror(code))
        try:
            entries = []
            entry = ctypes.c_void_p()
            which = _ACL_FIRST_ENTRY
            while _acl_get_entry(acl, which, ctypes.byref(entry)) == 0:
                entries.append(_read_entry(entry))
                which = _ACL_NEXT_ENTRY
            return entries
        finally:
            _acl_free(acl)

    def _clear_folder_acl(descriptor: int) -> None:
        empty = _acl_init(0)
        if not empty:
            _raise_errno()
        try:
            _check(_acl_set_fd_np(descriptor, empty, _ACL_TYPE_EXTENDED))
        finally:
            _acl_free(empty)

    def _user_uuid(uid: int) -> bytes:
        uuid = ctypes.create_string_buffer(16)
        code = _mbr_uid_to_uuid(uid, uuid)
        if code != 0:
            raise OSError(code, os.strerror(code))
        return uuid.raw

    def macos_folder_acl(descriptor: int, *, created: bool) -> MacFolderAcl:
        """Refuse or clear the ACL of a quarantine folder open as ``descriptor``.

        A folder that already existed is ``shared`` while another principal's
        entry lets it change the folder. Otherwise every entry is removed;
        ``unrestricted`` when some remain.
        """
        entries = folder_acl(descriptor)
        if not entries:
            return "private"
        if not created and others_can_change(entries, _user_uuid(os.geteuid())):
            return "shared"
        _clear_folder_acl(descriptor)
        return "unrestricted" if folder_acl(descriptor) else "private"

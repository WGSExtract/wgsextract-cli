"""Regressions for #2374: the macOS quarantine folder ACL check."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from wgsextract_cli.server import _private_folder_macos
from wgsextract_cli.server._private_folder_macos import AclEntry, others_can_change

USER = bytes(range(16))
OTHER = bytes(16)
ALLOW, DENY = 1, 2
LIST, ADD_FILE, SEARCH = 1 << 1, 1 << 2, 1 << 3
DELETE_CHILD, WRITE_SECURITY = 1 << 6, 1 << 12
READ_ATTRIBUTES, READ_EXTATTRIBUTES = 1 << 7, 1 << 9
READ_SECURITY, SYNCHRONIZE = 1 << 11, 1 << 20
GENERIC_ALL, GENERIC_WRITE = 1 << 21, 1 << 23


@pytest.mark.parametrize(
    ("entries", "changeable"),
    [
        ([], False),
        (
            [
                AclEntry(
                    ALLOW,
                    OTHER,
                    LIST
                    | SEARCH
                    | READ_ATTRIBUTES
                    | READ_EXTATTRIBUTES
                    | READ_SECURITY
                    | SYNCHRONIZE,
                )
            ],
            False,
        ),
        ([AclEntry(DENY, OTHER, ADD_FILE)], False),
        ([AclEntry(ALLOW, USER, ADD_FILE | DELETE_CHILD)], False),
        ([AclEntry(ALLOW, OTHER, ADD_FILE)], True),
        ([AclEntry(ALLOW, OTHER, WRITE_SECURITY)], True),
        ([AclEntry(ALLOW, OTHER, GENERIC_WRITE)], True),
        ([AclEntry(ALLOW, OTHER, GENERIC_ALL)], True),
        ([AclEntry(ALLOW, OTHER, LIST | (1 << 32))], True),
        ([AclEntry(ALLOW, USER, ADD_FILE), AclEntry(ALLOW, OTHER, DELETE_CHILD)], True),
    ],
    ids=[
        "none",
        "others-read",
        "others-denied",
        "user-write",
        "others-add-file",
        "others-write-acl",
        "others-generic-write",
        "others-generic-all",
        "others-read-and-unknown",
        "user-and-others",
    ],
)
def test_2374_only_another_principals_allow_entry_can_change_a_folder(
    entries: list[AclEntry], changeable: bool
) -> None:
    assert others_can_change(entries, USER) is changeable


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS extended ACLs")
@pytest.mark.parametrize(
    ("entry", "created", "access", "kept"),
    [
        ("everyone allow add_file", False, "shared", 1),
        ("everyone allow add_file", True, "private", 0),
        ("everyone allow list,search", False, "private", 0),
        ("{user} allow add_file,delete_child", False, "private", 0),
    ],
    ids=["others-write-kept", "others-write-new", "others-read", "user-write"],
)
def test_2374_macos_folder_acl_refuses_or_clears_real_entries(
    tmp_path: Path, entry: str, created: bool, access: str, kept: int
) -> None:
    import pwd

    folder = tmp_path / "quarantine"
    folder.mkdir(mode=0o700)
    user = pwd.getpwuid(os.geteuid()).pw_name
    subprocess.run(["chmod", "+a", entry.format(user=user), str(folder)], check=True)
    descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        assert _private_folder_macos.macos_folder_acl(descriptor, created=created) == (
            access
        )
        assert len(_private_folder_macos.folder_acl(descriptor)) == kept
    finally:
        os.close(descriptor)

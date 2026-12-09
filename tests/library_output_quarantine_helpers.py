"""Shared setup and deletion helpers for output quarantine regressions."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from wgsextract_cli.server import library_output_quarantine
from wgsextract_cli.server.library import file_stamp
from wgsextract_cli.server.library_browse import _directory
from wgsextract_cli.server.library_outputs import (
    unlink_verified_file,
    verify_regular_file_in_root,
)
from wgsextract_cli.server.operations import PathGuard

_MACOS_ACL = pytest.mark.skipif(sys.platform != "darwin", reason="macOS extended ACLs")
_OTHERS_MAY_CHANGE = "everyone allow list,search,add_file,add_subdirectory,delete_child"


def _add_acl_entry(path: Path, entry: str) -> None:
    subprocess.run(["chmod", "+a", entry, str(path)], check=True)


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


def _delete(path: Path, guard: PathGuard) -> None:
    verified = verify_regular_file_in_root(path, guard)
    unlink_verified_file(verified, guard, expected_stamp=file_stamp(verified.info))

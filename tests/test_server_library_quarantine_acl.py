"""Regressions for macOS output quarantine ACL failures (#2423)."""

from __future__ import annotations

import ctypes
import errno
import logging
from pathlib import Path

import pytest

from tests.library_output_quarantine_helpers import (
    _MACOS_ACL,
    _OTHERS_MAY_CHANGE,
    _add_acl_entry,
    _delete,
    _leave_in_quarantine,
    _make_file,
)
from wgsextract_cli.server import _private_folder_macos
from wgsextract_cli.server.library_output_quarantine import QUARANTINE_FOLDER
from wgsextract_cli.server.operations import PathGuard, RequestError


@_MACOS_ACL
def test_2423_macos_quarantine_acl_that_cannot_be_cleared_falls_back_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "genomes"
    output = _make_file(root / "Ann" / "wgse" / "calls.vcf.gz", b"generated")
    _add_acl_entry(
        output.parent, f"{_OTHERS_MAY_CHANGE},file_inherit,directory_inherit"
    )
    # Simulate an ACL write the filesystem accepts without removing the entries.
    monkeypatch.setattr(_private_folder_macos._system, "acl_set_fd_np", lambda *_: 0)

    with caplog.at_level(logging.WARNING):
        _delete(output, PathGuard([root], allow_destructive=True))

    assert not output.exists()
    assert not (output.parent / QUARANTINE_FOLDER).exists()
    assert "Deleting calls.vcf.gz in place instead" in caplog.text


@_MACOS_ACL
def test_2423_macos_acl_read_error_refuses_existing_quarantine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "genomes"
    folder = root / "Ann" / "wgse"
    output = _make_file(folder / "calls.vcf.gz", b"generated")
    left = _leave_in_quarantine(root, folder, "left.bam", b"left-behind")

    def acl_get_fd_denied(_fd: int, _acl_type: int) -> None:
        ctypes.set_errno(errno.EACCES)

    monkeypatch.setattr(
        _private_folder_macos._system, "acl_get_fd_np", acl_get_fd_denied
    )

    with pytest.raises(RequestError) as error:
        _delete(output, PathGuard([root], allow_destructive=True))

    assert (error.value.status, error.value.code) == (500, "delete_failed")
    assert f"its permissions can't be checked: [Errno {errno.EACCES}]" in str(
        error.value
    )
    assert output.read_bytes() == b"generated"
    assert left.read_bytes() == b"left-behind"
    assert not (folder / "left.bam").exists()

"""Same-directory publication without a second byte copy (#2905)."""

import errno
import os
import shutil
from pathlib import Path

import pytest

from wgsextract_cli.core import atomic_output


def unsupported_rename(source, destination):
    raise OSError(errno.ENOTSUP, "exclusive rename unsupported")


@pytest.mark.parametrize("fallback", [False, True])
def test_move_new_file_does_not_copy(tmp_path, monkeypatch, fallback):
    source, destination = tmp_path / "staged", tmp_path / "final"
    source.write_bytes(b"complete bytes")
    original_identity = source.stat()
    copies = []
    monkeypatch.setattr(shutil, "copy2", lambda *args: copies.append(args))
    if fallback:
        monkeypatch.setattr(atomic_output, "rename_noreplace", unsupported_rename)
    identity = atomic_output.move_new_file(source, destination)
    assert not source.exists()
    assert destination.read_bytes() == b"complete bytes"
    assert os.path.samestat(identity, original_identity)
    assert copies == []


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("existing", ["file", "symlink", "directory"])
def test_move_new_file_refuses_existing_destination(
    tmp_path, monkeypatch, fallback, existing
):
    source, destination = tmp_path / "staged", tmp_path / "final"
    source.write_bytes(b"new bytes")
    if existing == "file":
        destination.write_bytes(b"old bytes")
    elif existing == "symlink":
        try:
            destination.symlink_to(tmp_path / "absent")
        except OSError as error:
            if error.errno in {errno.ENOSYS, errno.ENOTSUP} or (
                os.name == "nt" and error.winerror == 1314
            ):
                pytest.skip(f"Symlinks unavailable: {error}")
            raise
    else:
        destination.mkdir()
    identity = destination.lstat()
    if fallback:
        monkeypatch.setattr(atomic_output, "rename_noreplace", unsupported_rename)
    with pytest.raises(FileExistsError):
        atomic_output.move_new_file(source, destination)
    assert os.path.samestat(destination.lstat(), identity)
    assert source.read_bytes() == b"new bytes"


@pytest.mark.parametrize("fallback", [False, True])
def test_move_new_file_destination_appears(tmp_path, monkeypatch, fallback):
    source, destination = tmp_path / "staged", tmp_path / "final"
    source.write_bytes(b"new bytes")
    native = atomic_output.rename_noreplace

    def race(src, dst):
        Path(dst).write_bytes(b"other writer")
        if fallback:
            unsupported_rename(src, dst)
        else:
            native(src, dst)

    monkeypatch.setattr(atomic_output, "rename_noreplace", race)
    with pytest.raises(FileExistsError):
        atomic_output.move_new_file(source, destination)
    assert destination.read_bytes() == b"other writer"
    assert source.read_bytes() == b"new bytes"


def test_move_new_file_requires_same_directory(tmp_path):
    source = tmp_path / "staged"
    source.write_bytes(b"new bytes")
    other = tmp_path / "other"
    other.mkdir()
    with pytest.raises(ValueError, match="same directory"):
        atomic_output.move_new_file(source, other / "final")
    assert source.read_bytes() == b"new bytes"


def test_move_new_file_does_not_fallback_on_permission_error(tmp_path, monkeypatch):
    source, destination = tmp_path / "staged", tmp_path / "final"
    source.write_bytes(b"new bytes")

    def denied(src, dst):
        raise PermissionError(errno.EACCES, "denied")

    monkeypatch.setattr(atomic_output, "rename_noreplace", denied)
    with pytest.raises(PermissionError):
        atomic_output.move_new_file(source, destination)
    assert not destination.exists()
    assert source.read_bytes() == b"new bytes"


@pytest.mark.parametrize(
    "platform,function,flags", [("linux", "renameat2", 1), ("darwin", "renamex_np", 4)]
)
@pytest.mark.parametrize("error", [0, errno.EEXIST, errno.ENOTSUP])
def test_rename_noreplace_native_flags(monkeypatch, platform, function, flags, error):
    import ctypes
    import sys
    from types import SimpleNamespace

    calls = []

    def rename(*args):
        calls.append(args)
        ctypes.set_errno(error)
        return -1 if error else 0

    library = SimpleNamespace(**{function: rename})
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(ctypes, "CDLL", lambda *args, **kwargs: library)
    if error:
        with pytest.raises(OSError) as caught:
            atomic_output.rename_noreplace("staged", "final")
        assert caught.value.errno == error
    else:
        atomic_output.rename_noreplace("staged", "final")
    expected = (
        (-100, b"staged", -100, b"final", flags)
        if platform == "linux"
        else (b"staged", b"final", flags)
    )
    assert calls == [expected]


def test_rename_noreplace_uses_windows_rename(monkeypatch):
    import sys

    calls = []

    def windows_rename(src, dst):
        calls.append((src, dst))
        raise FileExistsError(errno.EEXIST, "Windows rename refuses existing names")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "rename", windows_rename)
    with pytest.raises(FileExistsError):
        atomic_output.rename_noreplace("staged", "final")
    assert calls == [("staged", "final")]

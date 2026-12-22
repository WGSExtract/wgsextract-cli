"""New-output rollback must not remove another writer's replacement."""

import errno
import os
import sys
from pathlib import Path

import pytest

from wgsextract_cli.core.atomic_output import publish_new_output_set


@pytest.fixture
def publication_handles(monkeypatch):
    handles = []
    fdopen = os.fdopen

    def observe(*args, **kwargs):
        handle = fdopen(*args, **kwargs)
        handles.append(handle)
        return handle

    monkeypatch.setattr(os, "fdopen", observe)
    return handles


@pytest.mark.parametrize("mode", ["link", "cross-volume", "no-hard-links"])
@pytest.mark.parametrize(
    "window",
    [
        "after-publish",
        pytest.param(
            "unlink-recreate",
            marks=pytest.mark.skipif(
                sys.platform == "win32",
                reason="Windows may keep an unlinked, pinned name delete-pending; "
                "covered by test_windows_publication_recreate_is_safe",
            ),
        ),
    ],
)
def test_publish_new_output_set_preserves_other_writer(
    tmp_path, monkeypatch, publication_handles, mode, window
):
    """Observe pin ownership rather than rely on filesystem inode reuse."""
    sources = [tmp_path / name for name in ("staged1", "staged2")]
    first, second = [tmp_path / name for name in ("first", "second")]
    for source in sources:
        source.write_bytes(b"ours")
    link, rename = os.link, os.rename
    pinned = []

    def publish(operation, src, dst):
        if Path(dst) == second:
            if window == "unlink-recreate":
                identity = first.stat()
                pinned.append(
                    any(
                        not handle.closed
                        and os.path.samestat(os.fstat(handle.fileno()), identity)
                        for handle in publication_handles
                    )
                )
                first.unlink()
                first.write_bytes(b"other writer")
            raise OSError("second publication failed")
        operation(src, dst)
        if Path(dst) == first and window == "after-publish":
            replacement = tmp_path / "replacement"
            replacement.write_bytes(b"other writer")
            os.replace(replacement, first)

    def publish_link(src, dst):
        if mode == "no-hard-links":
            raise OSError(errno.EPERM, "no hard links")
        if mode == "cross-volume" and Path(src) in sources:
            raise OSError(errno.EXDEV, "another volume")
        publish(link, src, dst)

    monkeypatch.setattr(os, "link", publish_link)
    monkeypatch.setattr(os, "rename", lambda src, dst: publish(rename, src, dst))
    with pytest.raises(OSError, match="second publication failed"):
        publish_new_output_set(dict(zip(sources, (first, second), strict=True)))
    if window == "unlink-recreate":
        assert pinned == [True], "published inode must remain pinned until rollback"
    assert first.read_bytes() == b"other writer"
    assert not second.exists()
    assert all(handle.closed for handle in publication_handles)
    assert not list(tmp_path.glob("*.partial"))


@pytest.mark.parametrize("failure", [None, OSError, KeyboardInterrupt])
def test_publish_new_output_set_closes_pins_on_every_exit(
    tmp_path, monkeypatch, publication_handles, failure
):
    sources = [tmp_path / name for name in ("staged1", "staged2")]
    first, second = [tmp_path / name for name in ("first", "second")]
    for source in sources:
        source.write_bytes(b"ours")
    link, unlink = os.link, os.unlink

    def publish(src, dst):
        if Path(dst) == second and failure is not None:
            raise failure("second publication failed")
        link(src, dst)

    def remove(path, *args, **kwargs):
        if Path(path) == first:
            identity = first.stat()
            assert not any(
                not handle.closed
                and os.path.samestat(os.fstat(handle.fileno()), identity)
                for handle in publication_handles
            ), "close pin before rollback unlink for Windows"
        unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "link", publish)
    monkeypatch.setattr(os, "unlink", remove)
    outputs = dict(zip(sources, (first, second), strict=True))
    if failure is None:
        publish_new_output_set(outputs)
        assert first.read_bytes() == second.read_bytes() == b"ours"
    else:
        with pytest.raises(failure, match="second publication failed"):
            publish_new_output_set(outputs)
        assert not first.exists() and not second.exists()
    assert publication_handles
    assert all(handle.closed for handle in publication_handles)


@pytest.mark.parametrize("conversion_fails", [False, True])
def test_move_new_file_windows_pin_shares_delete_and_closes_handle(
    tmp_path, monkeypatch, conversion_fails
):
    """Exercise the Windows handle ownership boundary on every test host."""
    import ctypes
    from contextlib import ExitStack
    from types import SimpleNamespace

    from wgsextract_cli.core.atomic_output import move_new_file

    source, final = tmp_path / "staged", tmp_path / "final"
    source.write_bytes(b"ours")
    descriptors = []

    def create(path, access, sharing, security, disposition, flags, template):
        assert access == 0x80000000  # GENERIC_READ
        assert sharing == 0x07  # SHARE_READ | SHARE_WRITE | SHARE_DELETE
        assert disposition == 3  # OPEN_EXISTING
        descriptor = os.open(path, os.O_RDONLY)
        descriptors.append(descriptor)
        return descriptor

    def close(handle):
        os.close(handle)
        return True

    def convert(handle, flags):
        if conversion_fails:
            raise OSError("descriptor conversion failed")
        return handle

    # The fake Win32 handle is a CRT descriptor without real delete sharing.
    # Test handle ownership here; native rename behavior is covered separately.
    monkeypatch.setattr(
        os, "rename", lambda src, dst: Path(dst).write_bytes(Path(src).read_bytes())
    )
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(open_osfhandle=convert))
    monkeypatch.setattr(os, "O_BINARY", 0, raising=False)
    monkeypatch.setattr(
        ctypes,
        "WinDLL",
        lambda *args, **kwargs: SimpleNamespace(CreateFileW=create, CloseHandle=close),
        raising=False,
    )
    with ExitStack() as pins:
        if conversion_fails:
            with pytest.raises(OSError, match="descriptor conversion failed"):
                move_new_file(source, final, pins=pins, locked=False)
            assert source.read_bytes() == b"ours"
            assert not final.exists()
        else:
            identity = move_new_file(source, final, pins=pins, locked=False)
            assert os.path.samestat(os.fstat(descriptors[0]), identity)
            assert final.read_bytes() == b"ours"
    assert len(descriptors) == 1
    with pytest.raises(OSError) as error:
        os.fstat(descriptors[0])
    assert error.value.errno == errno.EBADF


@pytest.mark.skipif(sys.platform != "win32", reason="Windows delete-pending semantics")
@pytest.mark.parametrize(
    "mode", ["move", "move-fallback", "link", "cross-volume", "no-hard-links"]
)
def test_windows_publication_recreate_is_safe(
    tmp_path, monkeypatch, publication_handles, mode
):
    """A competing recreation must either be rejected or survive rollback."""
    from wgsextract_cli import api
    from wgsextract_cli.core import atomic_output

    sources = [tmp_path / name for name in ("r1.fastq", "r2.fastq")]
    first, second = [tmp_path / name for name in ("one.fastq.gz", "two.fastq.gz")]
    for index, source in enumerate(sources, 1):
        source.write_bytes(f"@read/{index}\nACGT\n+\nIIII\n".encode())
    link, rename, native = os.link, os.rename, atomic_output.rename_noreplace
    rejected = []
    pinned = []

    def publish(operation, src, dst):
        if Path(dst) == second:
            identity = first.stat()
            pinned.append(
                any(
                    not handle.closed
                    and os.path.samestat(os.fstat(handle.fileno()), identity)
                    for handle in publication_handles
                )
            )
            try:
                first.unlink()
                first.write_bytes(b"other writer")
            except OSError as error:
                assert isinstance(error, PermissionError) or error.winerror in (32, 33)
                rejected.append(True)
            else:
                rejected.append(False)
            raise OSError("second publication failed")
        operation(src, dst)

    def publish_link(src, dst):
        if mode == "no-hard-links":
            raise OSError(errno.EPERM, "no hard links")
        if mode == "cross-volume" and Path(src) in sources:
            raise OSError(errno.EXDEV, "another volume")
        publish(link, src, dst)

    def publish_native(src, dst):
        if mode == "move-fallback":
            raise OSError(errno.ENOTSUP, "exclusive rename unsupported")
        publish(native, src, dst)

    monkeypatch.setattr(os, "link", publish_link)
    monkeypatch.setattr(os, "rename", lambda src, dst: publish(rename, src, dst))
    monkeypatch.setattr(atomic_output, "rename_noreplace", publish_native)
    if mode.startswith("move"):
        result = api.reads.bin_quality(
            api.ReadsBinQualityParams(
                input=sources[0], input_r2=sources[1], output=first, output_r2=second
            ),
            check=False,
        )
        assert result.error and result.error.code == "fastq_publication_failed"
    else:
        with pytest.raises(OSError):
            publish_new_output_set(dict(zip(sources, (first, second), strict=True)))
    assert pinned == [True]
    assert len(rejected) == 1
    if rejected[0]:
        assert not first.exists()
    else:
        assert first.read_bytes() == b"other writer"
    assert not second.exists()
    assert all(handle.closed for handle in publication_handles)

"""Run the Windows staging logic against a mocked Win32/NT API on every host."""

from __future__ import annotations

import ctypes
import errno
import importlib.util
import os
import sys
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from wgsextract_cli.core import pinned_folder, windows_no_reparse

_REPARSE_ENCOUNTERED = 0xC000050B - (1 << 32)  # Signed NTSTATUS.
_OBJ_DONT_REPARSE = 0x1000
_FILE_OPEN_REPARSE_POINT = 0x00200000
_FILE_ATTRIBUTE_DIRECTORY = 0x10
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_FILE_ATTRIBUTE_OFFLINE = 0x1000
_FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x40000
_FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x400000
_CLOUD_TAG = 0x9000001A
_DEDUP_TAG = 0x80000013
_MOUNT_POINT_TAG = 0xA0000003
_SYMLINK_TAG = 0xA000000C
_FILE_ID_INFO = 18


def _load(module):
    spec = importlib.util.spec_from_file_location(
        f"{module.__name__}_test", module.__file__
    )
    assert spec is not None and spec.loader is not None
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


@pytest.fixture
def windows(monkeypatch):
    # Load isolated copies. Patch external APIs, not the walk or its checks.
    ntdll = SimpleNamespace(NtCreateFile=Mock(), RtlNtStatusToDosError=Mock())
    kernel = SimpleNamespace(
        CloseHandle=Mock(),
        GetDriveTypeW=Mock(return_value=3),
        QueryDosDeviceW=Mock(return_value=0),
        GetFileInformationByHandleEx=Mock(),
        GetFinalPathNameByHandleW=Mock(),
    )
    msvcrt = SimpleNamespace(get_osfhandle=lambda fd: fd, open_osfhandle=Mock())
    winerror = OSError(errno.EACCES, "Unable to query file information")
    libraries = {"ntdll": ntdll, "kernel32": kernel}
    with monkeypatch.context() as load:
        load.setattr(
            ctypes, "WinDLL", lambda name, **kw: libraries[name], raising=False
        )
        load.setitem(sys.modules, "msvcrt", msvcrt)
        load.setattr(sys, "platform", "win32")
        native = _load(windows_no_reparse)
        pinned = _load(pinned_folder)
    monkeypatch.setattr(ctypes, "WinError", lambda code: winerror, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 5, raising=False)
    monkeypatch.setattr(os, "supports_dir_fd", set())
    monkeypatch.setattr(os, "O_BINARY", getattr(os, "O_BINARY", 0), raising=False)
    version = SimpleNamespace(build=16299)
    monkeypatch.setattr(
        pinned,
        "sys",
        SimpleNamespace(platform="win32", getwindowsversion=lambda: version),
    )
    monkeypatch.setattr(pinned, "windows_no_reparse", native)
    return SimpleNamespace(
        native=native,
        pinned=pinned,
        kernel=kernel,
        ntdll=ntdll,
        msvcrt=msvcrt,
        winerror=winerror,
        version=version,
    )


def _native_creates(windows, outcomes):
    """Treat each nonnegative outcome as the next returned handle."""
    opens = []
    remaining = iter(outcomes)

    def create(
        handle,
        access,
        attrs,
        status,
        size,
        attrib,
        share,
        disposition,
        options,
        ea,
        ea_len,
    ):
        obj = attrs._obj
        opens.append(
            (
                obj.object_name.contents.buffer,
                obj.root_directory,
                obj.attributes,
                options,
            )
        )
        outcome = next(remaining)
        if outcome < 0:
            return outcome
        handle._obj.value = outcome
        return 0

    windows.ntdll.NtCreateFile.side_effect = create
    return opens


def _reparse_tag(
    windows,
    tag,
    *,
    attributes=_FILE_ATTRIBUTE_REPARSE_POINT,
    file_ids=None,
):
    default_id = (1, bytes(range(16)))

    def query(handle, info_class, result, size):
        if info_class == 9:  # FileAttributeTagInfo
            result._obj.attributes = attributes
            result._obj.tag = tag
            return True
        if info_class == _FILE_ID_INFO:
            vol, fid = (file_ids or {}).get(handle, default_id)
            result._obj.volume_serial_number = vol
            for idx, byte in enumerate(fid):
                result._obj.file_id[idx] = byte
            return True
        raise AssertionError(f"Unexpected info class {info_class}")

    windows.kernel.GetFileInformationByHandleEx.side_effect = query


def test_open_folders_retries_only_the_cloud_component_and_reopens_without_reparse_flag(
    windows,
):
    opens = _native_creates(windows, [10, _REPARSE_ENCOUNTERED, 20, 25, 30])
    _reparse_tag(
        windows,
        _CLOUD_TAG,
        attributes=_FILE_ATTRIBUTE_DIRECTORY | _FILE_ATTRIBUTE_REPARSE_POINT,
    )

    handles = windows.native.open_folders(PureWindowsPath(r"C:\cloud\cache"))
    try:
        assert handles == [10, 25, 30]
        assert [(name, parent) for name, parent, _, _ in opens] == [
            ("\\??\\C:\\", None),
            ("cloud", 10),
            ("cloud", 10),
            ("cloud", 10),
            ("cache", 25),
        ]
        assert opens[1][2] & _OBJ_DONT_REPARSE
        # Probe handle opens with FILE_OPEN_REPARSE_POINT to verify tag & FileIdInfo.
        assert not opens[2][2] & _OBJ_DONT_REPARSE
        assert opens[2][3] & _FILE_OPEN_REPARSE_POINT
        # Reopened handle omits both OBJ_DONT_REPARSE and FILE_OPEN_REPARSE_POINT.
        assert not opens[3][2] & _OBJ_DONT_REPARSE
        assert not opens[3][3] & _FILE_OPEN_REPARSE_POINT
        assert opens[4][2] & _OBJ_DONT_REPARSE
        # Probe handle was closed after confirming FileIdInfo on the reopened handle.
        assert [c.args[0] for c in windows.kernel.CloseHandle.call_args_list] == [20]
    finally:
        windows.native.close_handles(handles)


@pytest.mark.parametrize(
    "tag",
    [_MOUNT_POINT_TAG, _SYMLINK_TAG, 0],
    ids=["mount or junction", "symlink", "unknown"],
)
def test_open_folders_refuses_name_surrogate_or_unknown_tags(windows, tag):
    _native_creates(windows, [10, _REPARSE_ENCOUNTERED, 20])
    _reparse_tag(windows, tag)

    with pytest.raises(OSError) as refused:
        windows.native.open_folders(PureWindowsPath(r"C:\folder"))

    assert refused.value.errno == errno.ELOOP
    assert [c.args[0] for c in windows.kernel.CloseHandle.call_args_list] == [20, 10]


def test_open_folders_does_not_retry_the_absolute_volume_open(windows):
    opens = _native_creates(windows, [_REPARSE_ENCOUNTERED])

    with pytest.raises(OSError) as refused:
        windows.native.open_folders(PureWindowsPath(r"C:\cloud"))

    assert refused.value.errno == errno.ELOOP
    assert len(opens) == 1


def _server_2019(windows, mapping, *, refused=("\\??\\C:\\",), junction=None):
    """Refuse the drive letter's own link under OBJ_DONT_REPARSE, as build 17763 does."""
    opens = []

    def create(handle, access, attrs, *rest):
        obj = attrs._obj
        name = obj.object_name.contents.buffer
        opens.append((name, obj.root_directory))
        assert obj.attributes & _OBJ_DONT_REPARSE
        if name in (*refused, junction):
            return _REPARSE_ENCOUNTERED
        handle._obj.value = len(opens) * 10
        return 0

    def query(drive, buffer, size):
        assert drive == "C:"
        buffer.value = mapping
        return len(mapping)

    windows.ntdll.NtCreateFile.side_effect = create
    windows.kernel.QueryDosDeviceW.side_effect = query
    return opens


def _walk(windows, walker):
    """Walk ``C:\\Root``, returning the OSError if it is refused."""
    path = PureWindowsPath(r"C:\Root")
    try:
        if walker == "open_folders":
            windows.native.close_handles(windows.native.open_folders(path))
        elif walker == "windows_directory":
            with windows.native.windows_directory(path, ()):
                pass
        else:
            windows.native.verify_windows_anchored_dir(path)
    except OSError as error:
        return error
    return None


_WALKERS = ["open_folders", "windows_directory", "verify_windows_anchored_dir"]


@pytest.mark.parametrize("walker", _WALKERS)
def test_3070_opens_the_volume_device_when_the_drive_letter_is_refused(windows, walker):
    opens = _server_2019(windows, "\\Device\\HarddiskVolume2")

    assert _walk(windows, walker) is None
    assert opens == [
        ("\\??\\C:\\", None),
        ("\\Device\\HarddiskVolume2\\", None),
        ("Root", 20),
    ]
    assert [c.args[0] for c in windows.kernel.CloseHandle.call_args_list] == [30, 20]


@pytest.mark.parametrize("walker", _WALKERS[1:])
def test_3070_still_refuses_a_junction_below_the_volume_device(windows, walker):
    opens = _server_2019(windows, "\\Device\\HarddiskVolume2", junction="Root")

    error = _walk(windows, walker)

    assert error is not None and error.errno == errno.ELOOP
    assert opens[-1] == ("Root", 20)
    assert [c.args[0] for c in windows.kernel.CloseHandle.call_args_list] == [20]


@pytest.mark.parametrize(
    ("mapping", "refused", "expected_opens"),
    [
        ("\\??\\D:\\folder", ("\\??\\C:\\",), 1),
        ("\\Device\\LanmanRedirector\\;C:0\\server\\share", ("\\??\\C:\\",), 1),
        ("\\Device\\Volume2", ("\\??\\C:\\", "\\Device\\Volume2\\"), 2),
    ],
    ids=["SUBST", "network", "device also refused"],
)
def test_3070_refuses_drives_without_a_direct_volume_device(
    windows, mapping, refused, expected_opens
):
    opens = _server_2019(windows, mapping, refused=refused)

    error = _walk(windows, "open_folders")

    assert error is not None and error.errno == errno.ELOOP
    assert len(opens) == expected_opens


def test_open_file_checks_tag_and_reopens_without_reparse_flag_before_truncating(
    windows, tmp_path
):
    opens = _native_creates(windows, [_REPARSE_ENCOUNTERED, 20, 25])
    _reparse_tag(windows, _CLOUD_TAG)
    path = tmp_path / "staged"
    path.write_bytes(b"unmodified until tag check")
    with path.open("r+b") as staged:

        def as_descriptor(handle, flags):
            assert handle == 25
            assert path.read_bytes() == b"unmodified until tag check"
            return os.dup(staged.fileno())

        windows.msvcrt.open_osfhandle.side_effect = as_descriptor
        os.close(windows.native.open_file(10, "staged", os.O_WRONLY | os.O_TRUNC))
    assert path.read_bytes() == b""
    # Neither native create (initial, probe, or reopen) may overwrite the object.
    assert all(call.args[7] == 1 for call in windows.ntdll.NtCreateFile.call_args_list)
    assert opens[1][3] & _FILE_OPEN_REPARSE_POINT
    assert not (opens[2][3] & _FILE_OPEN_REPARSE_POINT)
    assert [c.args[0] for c in windows.kernel.CloseHandle.call_args_list] == [20]


def test_open_folders_fails_closed_when_the_tag_query_fails(windows):
    _native_creates(windows, [10, _REPARSE_ENCOUNTERED, 20])
    windows.kernel.GetFileInformationByHandleEx.return_value = False

    with pytest.raises(OSError, match="Unable to query file information"):
        windows.native.open_folders(PureWindowsPath(r"C:\cloud"))

    assert [c.args[0] for c in windows.kernel.CloseHandle.call_args_list] == [20, 10]


@pytest.mark.parametrize("build", [16298, 16299], ids=["before 1709", "1709"])
def test_open_staged_falls_back_on_einval_only_before_windows_1709(
    windows, tmp_path, monkeypatch, build
):
    windows.version.build = build
    monkeypatch.setattr(windows.native, "on_local_drive", lambda path: True)
    error = OSError(errno.EINVAL, "OBJ_DONT_REPARSE unsupported")
    monkeypatch.setattr(windows.native, "open_folders", Mock(side_effect=error))
    path = Path(os.path.realpath(tmp_path), "staged")
    path.write_bytes(b"old data")

    def final_path(handle, buffer, size, flags):
        buffer.value = str(path)
        return len(buffer.value)

    windows.kernel.GetFinalPathNameByHandleW.side_effect = final_path
    write = os.O_WRONLY | os.O_TRUNC
    if build == 16298:
        with (
            pytest.warns(RuntimeWarning, match="checking staged paths by name"),
            windows.pinned.open_staged(path, write, "wb", label="partial") as staged,
        ):
            staged.write(b"new")
        assert path.read_bytes() == b"new"
        windows.kernel.GetFinalPathNameByHandleW.assert_called_once()
    else:
        with pytest.raises(OSError, match="OBJ_DONT_REPARSE unsupported"):
            windows.pinned.open_staged(path, write, "wb", label="partial")
        assert path.read_bytes() == b"old data"
        windows.kernel.GetFinalPathNameByHandleW.assert_not_called()


def test_open_staged_refuses_an_unverifiable_final_path_without_truncating(
    windows, tmp_path, monkeypatch
):
    monkeypatch.setattr(windows.native, "on_local_drive", lambda path: False)
    path = tmp_path / "staged"
    path.write_bytes(b"old data")
    windows.kernel.GetFinalPathNameByHandleW.return_value = 0

    with pytest.raises(
        windows.pinned.StagedPathError, match="Cannot verify the drive"
    ) as refused:
        windows.pinned.open_staged(
            path, os.O_WRONLY | os.O_TRUNC, "wb", label="partial"
        )

    assert refused.value.__cause__ is windows.winerror
    assert path.read_bytes() == b"old data"
    fd = windows.kernel.GetFinalPathNameByHandleW.call_args.args[0]
    with pytest.raises(OSError) as closed:
        os.fstat(fd)
    assert closed.value.errno == errno.EBADF


@pytest.mark.parametrize("pin", [False, True], ids=["unpinned", "pinned"])
def test_2654_windows_directory_walks_without_reparse_and_closes_handles(windows, pin):
    opens = _native_creates(windows, [10, 20, 30])

    with windows.native.windows_directory(
        PureWindowsPath(r"C:\Root"), ("sub",), pin=pin
    ) as handle:
        assert handle == 30

    assert [(name, parent) for name, parent, _, _ in opens] == [
        ("\\??\\C:\\", None),
        ("Root", 10),
        ("sub", 20),
    ]
    assert all(attrs & _OBJ_DONT_REPARSE for _, _, attrs, _ in opens)
    expected_share = 0x01 if pin else 0x03
    assert [call.args[6] for call in windows.ntdll.NtCreateFile.call_args_list] == [
        expected_share,
        expected_share,
        expected_share,
    ]
    assert [c.args[0] for c in windows.kernel.CloseHandle.call_args_list] == [
        30,
        20,
        10,
    ]


def test_2654_windows_directory_refuses_reparse_without_retry(windows):
    opens = _native_creates(windows, [10, _REPARSE_ENCOUNTERED])

    with pytest.raises(OSError) as refused:
        with windows.native.windows_directory(PureWindowsPath(r"C:\link"), ()):
            pass

    assert refused.value.errno == errno.ELOOP
    assert len(opens) == 2
    assert [c.args[0] for c in windows.kernel.CloseHandle.call_args_list] == [10]


def test_2654_open_windows_viewer_opens_readonly_and_rejects_bad_parts(
    windows, tmp_path
):
    sample = tmp_path / "sample.bam"
    sample.write_bytes(b"BAM-header")
    _native_creates(windows, [10, 20, 30])

    with sample.open("rb") as backing:
        windows.msvcrt.open_osfhandle.side_effect = lambda handle, flags: os.dup(
            backing.fileno()
        )
        with windows.native.open_windows_viewer(
            PureWindowsPath(r"C:\Genomes"),
            ("sample.bam",),
            share_write=True,
            share_delete=False,
        ) as stream:
            assert stream.read() == b"BAM-header"

    file_call = windows.ntdll.NtCreateFile.call_args_list[-1]
    assert file_call.args[6] == 0x03  # FILE_SHARE_READ | FILE_SHARE_WRITE
    for bad_parts in ((), ("..",), ("a:stream",), (".",)):
        with pytest.raises(ValueError):
            with windows.native.open_windows_viewer(
                PureWindowsPath(r"C:\Genomes"), bad_parts
            ):
                pass


@pytest.mark.parametrize("offline_flag", [0x1000, 0x40000, 0x400000])
def test_2654_open_windows_viewer_refuses_offline_placeholder_before_data_open(
    windows, offline_flag
):
    from wgsextract_cli.core.dataless_io import OnlineOnlyError

    # Only 3 handles are supplied: volume, Genomes, and the attributes-only check.
    # A 4th NtCreateFile (data open) would exhaust the mock and fail immediately.
    _native_creates(windows, [10, 20, 30])

    def query_offline(handle, info_class, result, size):
        assert info_class == 0  # FileBasicInfo
        result._obj.attributes = offline_flag
        return True

    windows.kernel.GetFileInformationByHandleEx.side_effect = query_offline
    with pytest.raises(OnlineOnlyError):
        with windows.native.open_windows_viewer(
            PureWindowsPath(r"C:\Genomes"),
            ("placeholder.bam",),
            check_offline=True,
        ):
            pass

    assert len(windows.ntdll.NtCreateFile.call_args_list) == 3
    meta_access = windows.ntdll.NtCreateFile.call_args_list[-1].args[1]
    assert meta_access & 0x01 == 0  # FILE_READ_DATA was never requested
    assert [c.args[0] for c in windows.kernel.CloseHandle.call_args_list] == [
        30,
        20,
        10,
    ]


def test_2654_windows_change_time_reads_file_basic_info(windows, tmp_path):
    sample = tmp_path / "sample.bam"
    sample.write_bytes(b"x")

    def query(handle, info_class, result, size):
        assert info_class == 0  # FileBasicInfo
        result._obj.changed = 133500000000000000
        return True

    windows.kernel.GetFileInformationByHandleEx.side_effect = query
    with sample.open("rb") as stream:
        assert windows.native.windows_change_time(stream) == 133500000000000000


@pytest.mark.parametrize("bad_name", ["", ".", "..", "a/b", r"a\b", "a:ads"])
def test_2654_open_file_and_folders_reject_invalid_components(windows, bad_name):
    with pytest.raises(OSError) as file_err:
        windows.native.open_file(10, bad_name, os.O_RDONLY)
    assert file_err.value.errno == errno.EINVAL

    if bad_name in ("..", "a:ads"):
        with pytest.raises(OSError) as folder_err:
            windows.native.open_folders(PureWindowsPath("C:\\") / bad_name)
        assert folder_err.value.errno == errno.EINVAL


@pytest.mark.parametrize(
    "tag",
    [_CLOUD_TAG, _DEDUP_TAG],
    ids=["onedrive-hydrated", "ntfs-dedup"],
)
def test_2646_non_surrogate_reparse_file_reopens_for_normal_minifilter_io(
    windows, tmp_path, tag
):
    opens = _native_creates(windows, [_REPARSE_ENCOUNTERED, 20, 25])
    _reparse_tag(windows, tag)
    sample = tmp_path / "hydrated.bam"
    sample.write_bytes(b"real content")
    with sample.open("rb") as backing:
        windows.msvcrt.open_osfhandle.side_effect = lambda handle, flags: (
            os.dup(backing.fileno())
            if handle == 25
            else pytest.fail("raw probe handle returned")
        )
        fd = windows.native.open_file(10, "hydrated.bam", os.O_RDONLY)
        try:
            assert os.read(fd, 32) == b"real content"
        finally:
            os.close(fd)

    assert len(opens) == 3
    assert opens[0][2] & _OBJ_DONT_REPARSE
    assert opens[1][3] & _FILE_OPEN_REPARSE_POINT
    assert not (opens[2][2] & _OBJ_DONT_REPARSE)
    assert not (opens[2][3] & _FILE_OPEN_REPARSE_POINT)
    # Probe handle denied FILE_SHARE_DELETE (0x04) so the entry could not be swapped.
    probe_call = windows.ntdll.NtCreateFile.call_args_list[1]
    assert not (probe_call.args[6] & 0x04)
    assert [c.args[0] for c in windows.kernel.CloseHandle.call_args_list] == [20]


@pytest.mark.parametrize(
    "offline_attr",
    [
        _FILE_ATTRIBUTE_OFFLINE,
        _FILE_ATTRIBUTE_RECALL_ON_OPEN,
        _FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
    ],
    ids=["offline", "recall-on-open", "recall-on-data-access"],
)
def test_2646_online_only_cloud_placeholder_file_is_refused_without_hydration(
    windows, offline_attr
):
    opens = _native_creates(windows, [_REPARSE_ENCOUNTERED, 20, 25])
    _reparse_tag(
        windows,
        _CLOUD_TAG,
        attributes=_FILE_ATTRIBUTE_REPARSE_POINT | offline_attr,
    )

    with pytest.raises(OSError) as refused:
        windows.native.open_file(10, "placeholder.bam", os.O_RDONLY)

    assert refused.value.errno == errno.EDEADLK
    # Stopped after the probe handle — never reopened without FILE_OPEN_REPARSE_POINT.
    assert len(opens) == 2
    assert [c.args[0] for c in windows.kernel.CloseHandle.call_args_list] == [20]


def test_2646_reparse_reopen_refuses_file_id_mismatch_and_closes_both_handles(
    windows, tmp_path
):
    _native_creates(windows, [_REPARSE_ENCOUNTERED, 20, 25])
    _reparse_tag(
        windows,
        _CLOUD_TAG,
        file_ids={
            20: (1, b"\x01" * 16),
            25: (1, b"\x02" * 16),
        },
    )
    target = tmp_path / "swapped"
    target.write_bytes(b"untouched")

    with pytest.raises(OSError) as refused:
        windows.native.open_file(10, "swapped", os.O_WRONLY | os.O_TRUNC)

    assert refused.value.errno == errno.ELOOP
    assert target.read_bytes() == b"untouched"
    assert [c.args[0] for c in windows.kernel.CloseHandle.call_args_list] == [25, 20]


def test_2646_exclusive_create_does_not_reopen_existing_reparse_point(windows):
    opens = _native_creates(windows, [_REPARSE_ENCOUNTERED, 20])
    _reparse_tag(windows, _CLOUD_TAG)

    with pytest.raises(OSError) as refused:
        windows.native.open_file(10, "existing", os.O_WRONLY | os.O_CREAT | os.O_EXCL)

    assert refused.value.errno == errno.ELOOP
    assert len(opens) == 1


@pytest.mark.parametrize("bad_name", ["", ".", "..", "a/b", r"a\b", "file.txt:ads"])
def test_2646_pinned_folder_rejects_dot_and_ads_components_on_windows(
    windows, bad_name
):
    folder = windows.pinned.PinnedFolder(PureWindowsPath(r"C:\Genomes"), None, [10])
    with pytest.raises(windows.pinned.StagedPathError) as child_err:
        folder.child(bad_name)
    assert child_err.value.errno == errno.EINVAL

    with pytest.raises(windows.pinned.StagedPathError) as open_err:
        folder.open(bad_name, os.O_RDONLY)
    assert open_err.value.errno == errno.EINVAL


@pytest.mark.parametrize(
    "bad_folder",
    [r"C:\Genomes\.\sub", r"C:\Genomes\..\other", r"C:\Genomes\sub:stream"],
)
def test_2646_pin_folder_unresolved_rejects_dot_parent_and_ads(windows, bad_folder):
    with pytest.raises(windows.pinned.StagedPathError) as err:
        windows.pinned.pin_folder(bad_folder, resolve=False)
    assert err.value.errno == errno.EINVAL


@pytest.mark.parametrize("bad_root", [r"C:\Genomes\..", r"C:\Genomes\sub:ads"])
def test_2646_windows_directory_rejects_invalid_root_components(windows, bad_root):
    with pytest.raises(ValueError, match="Invalid directory path component"):
        with windows.native.windows_directory(PureWindowsPath(bad_root), ()):
            pass


@pytest.mark.parametrize(
    "winerror", [1, 50, 87], ids=["invalid-fn", "not-supported", "invalid-param"]
)
@pytest.mark.parametrize("fail_on", ["probe", "reopened"])
def test_2646_reparse_reopen_unsupported_file_id_info_fails_closed_with_diagnostic(
    windows, monkeypatch, winerror, fail_on
):
    import ctypes

    opens = _native_creates(windows, [_REPARSE_ENCOUNTERED, 20, 25])
    target_handle = 20 if fail_on == "probe" else 25

    def query(handle, info_class, result, size):
        if info_class == 9:  # FileAttributeTagInfo
            result._obj.attributes = _FILE_ATTRIBUTE_REPARSE_POINT
            result._obj.tag = _CLOUD_TAG
            return True
        if info_class == _FILE_ID_INFO:
            if handle == target_handle:
                return False
            result._obj.volume_serial_number = 1
            for idx in range(16):
                result._obj.file_id[idx] = idx
            return True
        raise AssertionError(f"Unexpected info class {info_class}")

    windows.kernel.GetFileInformationByHandleEx.side_effect = query
    monkeypatch.setattr(ctypes, "get_last_error", lambda: winerror)

    with pytest.raises(OSError) as refused:
        windows.native.open_file(10, "cloud.bam", os.O_RDONLY)

    assert refused.value.errno == errno.ENOTSUP
    assert "FileIdInfo" in str(refused.value)
    assert "refusing unverified reopen" in str(refused.value)
    if fail_on == "probe":
        # Never proceeded to reopen without FILE_OPEN_REPARSE_POINT.
        assert len(opens) == 2
        assert [c.args[0] for c in windows.kernel.CloseHandle.call_args_list] == [20]
    else:
        assert len(opens) == 3
        assert [c.args[0] for c in windows.kernel.CloseHandle.call_args_list] == [
            25,
            20,
        ]

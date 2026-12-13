import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.htslib_helpers import needs_tools, sam_to_bam, write_fasta
from wgsextract_cli.core import storage_placement
from wgsextract_cli.core.storage_placement import StorageInspector
from wgsextract_cli.main import main


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/data/Dropbox (Personal)/working", "cloud"),
        ("/Users/alex/Library/Mobile Documents/com~apple~CloudDocs/Work", "cloud"),
        ("/Users/alex/Library/CloudStorage/OneDrive-Personal/work", "cloud"),
        ("/data/Dropbox backup/work", None),
        ("/data/Google Drive/../local", None),
    ],
)
def test_1727_recognizes_known_cloud_folders_not_similar_names(
    monkeypatch, path, expected
):
    monkeypatch.setattr(storage_placement.sys, "platform", "linux")
    assert StorageInspector().classify(path) == expected


def test_1727_linux_decodes_spaces_and_uses_the_most_specific_mount(monkeypatch):
    monkeypatch.setattr(storage_placement.sys, "platform", "linux")
    mountinfo = (
        "1 0 0:1 / / rw - ext4 /dev/main rw\n"
        r"2 1 0:2 / /mnt/Lab\040Share rw - nfs4 host:/lab rw"
        "\n"
        r"3 2 0:3 / /mnt/Lab\040Share/local rw - ext4 /dev/local rw"
        "\n"
        r"5 2 0:5 / /mnt/Lab\040Share/scratch rw - tmpfs  rw,size=1024k"
        "\n"
        "not a mountinfo record\n"
        "4 1 0:4 / /mnt/google rw - fuse.drivefs drivefs rw\n"
    )
    monkeypatch.setattr(Path, "read_text", lambda *args, **kwargs: mountinfo)
    inspector = StorageInspector()
    assert inspector.classify("/mnt/Lab Share/not-yet-created/run") == "network"
    assert inspector.classify("/mnt/Lab Share/local/run") is None
    assert inspector.classify("/mnt/Lab Share/scratch/run") is None
    assert inspector.classify("/mnt/Lab Shared/run") is None
    assert inspector.classify("/mnt/google/My Drive") == "cloud"


def test_1727_macos_mount_types_distinguish_smb_from_external_ssd(monkeypatch):
    monkeypatch.setattr(storage_placement.sys, "platform", "darwin")
    listing = (
        "/dev/disk1 on / (apfs, local, read-only)\n"
        "//lab@server/share on /Volumes/Lab Share (smbfs, nodev)\n"
        "/dev/disk2 on /Volumes/External SSD (exfat, local)\n"
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kw: subprocess.CompletedProcess(args, 0, listing),
    )
    inspector = StorageInspector()
    assert inspector.classify("/Volumes/Lab Share/run") == "network"
    assert inspector.classify("/Volumes/External SSD/run") is None


@pytest.mark.skipif(os.name == "nt", reason="macOS directory-entry semantics")
def test_1727_macos_detects_an_icloud_desktop_alias_without_touching_target(
    monkeypatch, tmp_path
):
    tmp_path = tmp_path.resolve()
    monkeypatch.setattr(storage_placement.sys, "platform", "darwin")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    listing = "/dev/disk1 on / (apfs, local)\n"
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kw: subprocess.CompletedProcess(args, 0, listing),
    )
    (tmp_path / "Desktop").symlink_to(
        tmp_path / "Library/Mobile Documents/com~apple~CloudDocs/Desktop",
        target_is_directory=True,
    )
    (tmp_path / "Documents").mkdir()
    inspector = StorageInspector()
    assert inspector.classify(tmp_path / "Desktop/work") == "cloud"
    assert inspector.classify(tmp_path / "Documents/work") is None


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (r"\\server\share\scratch", "network"),
        (r"\\?\UNC\server\share\scratch", "network"),
        (r"Z:\scratch", "network"),
        (r"C:\Users\alex\OneDrive - Lab\ref", "cloud"),
        (r"\\server\share\alex\OneDrive - Lab\ref", "cloud"),
    ],
)
def test_1727_windows_detects_unc_and_mapped_drives(monkeypatch, path, expected):
    monkeypatch.setattr(storage_placement.sys, "platform", "win32")
    monkeypatch.setattr(
        storage_placement, "windows_remote_drive", lambda root: root == "Z:\\"
    )
    assert StorageInspector().classify(path) == expected


def test_2656_windows_remote_drive_binds_win32_signature_and_drive_remote(monkeypatch):
    import ctypes
    from ctypes import wintypes
    from types import SimpleNamespace

    seen: list[str] = []

    def get_drive_type(root: str) -> int:
        seen.append(root)
        return 4 if root == "Z:\\" else 3

    kernel32 = SimpleNamespace(GetDriveTypeW=get_drive_type)
    monkeypatch.setattr(storage_placement.sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "WinDLL", lambda _name: kernel32, raising=False)
    assert storage_placement.windows_remote_drive("Z:\\") is True
    assert storage_placement.windows_remote_drive("C:\\") is False
    assert seen == ["Z:\\", "C:\\"]
    assert get_drive_type.argtypes == (wintypes.LPCWSTR,)  # type: ignore[attr-defined]
    assert get_drive_type.restype is wintypes.UINT  # type: ignore[attr-defined]


@needs_tools("samtools")
@pytest.mark.parametrize(
    ("storage", "scratch_dir", "expected"),
    [
        ("cloud", None, {("cloud_synced_storage", "scratch", True)}),
        ("cloud", "local", {("cloud_synced_storage", "output", False)}),
        ("local", "Google Drive", {("cloud_synced_storage", "scratch", False)}),
        ("network", None, {("network_storage", "scratch", True)}),
        ("network", "local", set()),
    ],
)
def test_1727_sort_warns_when_output_is_also_scratch(
    tmp_path, capsys, monkeypatch, storage, scratch_dir, expected
):
    if storage == "network" and sys.platform != "linux":
        pytest.skip("This case supplies a Linux mount-table fixture")
    reference = write_fasta(tmp_path / "Dropbox" / "ref.fa", {"chr1": "A" * 100})
    source = sam_to_bam(
        ["@SQ\tSN:chr1\tLN:100", "read\t0\tchr1\t1\t60\t4M\t*\t0\t0\tAAAA\tIIII"],
        tmp_path / "sample.bam",
    )
    if storage == "cloud":
        output = tmp_path / "OneDrive" / "results"
    elif storage == "network":
        output = tmp_path / "share" / "results"
        mount = output.parent.as_posix().replace(" ", r"\040")
        read_text = Path.read_text

        def fake_mount_table(path, *args, **kwargs):
            if path == Path("/proc/self/mountinfo"):
                return f"1 0 0:1 / {mount} rw - nfs server:/share rw\n"
            return read_text(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", fake_mount_table)
    else:
        output = tmp_path / "results"

    config = tmp_path / "config.toml"
    scratch = tmp_path / scratch_dir if scratch_dir else None
    if scratch:
        scratch.mkdir()
    config.write_text(
        f"temp_directory = {json.dumps(str(scratch))}\n" if scratch else "",
        encoding="utf-8",
    )
    main([
        "reads", "sort", "--input", source, "--ref", str(reference),
        "--outdir", str(output), "--threads", "1", "--config", str(config),
        "--json",
    ])  # fmt: skip
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "ok", result["error"]
    assert (output / "sample_sorted.bam").is_file()
    placements = [
        warning
        for warning in result["warnings"]
        if warning["code"] in {"cloud_synced_storage", "network_storage"}
    ]
    assert {
        (
            warning["code"],
            warning["details"]["role"],
            warning["details"]["scratch_fallback"],
        )
        for warning in placements
    } == expected | {("cloud_synced_storage", "reference", False)}
    for warning in placements:
        details = warning["details"]
        where = {
            "reference": reference.parent,
            "output": output,
            "scratch": scratch or output,
        }
        assert Path(details["path"]) == where[details["role"]]
        assert details["hint"]

"""Windows tool-path admission reflects the executable's manifest capabilities."""

import os
from contextlib import suppress
from pathlib import Path

import pytest

from wgsextract_cli.core import windows_native_paths
from wgsextract_cli.core.errors import WGSExtractError


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (r"D:\calls\sample.vcf", (False, False)),
        (r"D:\résumé\sample.vcf", (False, False)),
        (r"D:\日本\sample.vcf", (True, False)),
        ("D:\\" + "folder\\" * 50 + "calls.vcf", (False, True)),
        (r"\\server\share\日本.vcf", (True, False)),
    ],
)
def test_native_path_requirements_keep_representable_names_and_unc_paths(
    path, expected
):
    assert windows_native_paths.path_requirements(path, "cp1252") == expected


def test_2989_2990_legacy_native_build_names_path_and_workaround(tmp_path, monkeypatch):
    executable = tmp_path / "bcftools.exe"
    executable.write_bytes(b"OS resource boundary fixture")
    executable.chmod(0o755)
    monkeypatch.setattr(windows_native_paths, "is_windows_host", lambda: True)
    monkeypatch.setattr(windows_native_paths, "ansi_encoding", lambda: "cp1252")
    monkeypatch.setattr(windows_native_paths, "read_manifests", lambda _path: {})
    source = r"D:\日本\calls.vcf"

    with pytest.raises(WGSExtractError) as failed:
        windows_native_paths.validate_native_paths([str(executable), "view", source])

    assert source in str(failed.value)
    assert "bcftools" in str(failed.value)
    assert "short" in str(failed.value) and "ASCII" in str(failed.value)


def test_manifested_native_build_accepts_long_unicode_paths(tmp_path, monkeypatch):
    executable = tmp_path / "samtools.exe"
    executable.write_bytes(b"OS resource boundary fixture")
    executable.chmod(0o755)
    manifest = b'<assembly xmlns="urn:schemas-microsoft-com:asm.v1"><application xmlns="urn:schemas-microsoft-com:asm.v3"><windowsSettings><activeCodePage xmlns="http://schemas.microsoft.com/SMI/2019/WindowsSettings">UTF-8</activeCodePage><longPathAware xmlns="http://schemas.microsoft.com/SMI/2016/WindowsSettings">true</longPathAware></windowsSettings></application></assembly>'
    monkeypatch.setattr(windows_native_paths, "is_windows_host", lambda: True)
    monkeypatch.setattr(windows_native_paths, "ansi_encoding", lambda: "cp1252")
    monkeypatch.setattr(
        windows_native_paths, "read_manifests", lambda _path: {0: manifest}
    )

    windows_native_paths.validate_native_paths(
        [str(executable), "view", "D:\\" + "日本\\" * 100 + "calls.bam"]
    )


def test_ascii_paths_do_not_read_executable_resources(tmp_path, monkeypatch):
    executable = tmp_path / "bcftools.exe"
    executable.write_bytes(b"OS resource boundary fixture")
    executable.chmod(0o755)
    monkeypatch.setattr(windows_native_paths, "is_windows_host", lambda: True)

    def no_resource_read(_path: Path):
        pytest.fail("ordinary ASCII paths should not probe the executable manifest")

    monkeypatch.setattr(windows_native_paths, "read_manifests", no_resource_read)
    windows_native_paths.validate_native_paths(
        [str(executable), "view", r"D:\calls.vcf"]
    )


def test_refused_native_path_closes_unlaunched_stderr_pipe(tmp_path, monkeypatch):
    from wgsextract_cli.core.utils import run_command

    executable = tmp_path / "bcftools.exe"
    executable.write_bytes(b"OS resource boundary fixture")
    executable.chmod(0o755)
    monkeypatch.setattr(windows_native_paths, "is_windows_host", lambda: True)
    monkeypatch.setattr(windows_native_paths, "ansi_encoding", lambda: "cp1252")
    monkeypatch.setattr(windows_native_paths, "read_manifests", lambda _path: {})
    descriptors = []
    real_pipe = os.pipe

    def pipe():
        pair = real_pipe()
        descriptors.extend(pair)
        return pair

    monkeypatch.setattr(os, "pipe", pipe)
    try:
        with pytest.raises(WGSExtractError):
            run_command([executable, "view", r"D:\日本\calls.vcf"])
        assert descriptors
        for descriptor in descriptors:
            with pytest.raises(OSError):
                os.fstat(descriptor)
    finally:
        for descriptor in descriptors:
            with suppress(OSError):
                os.close(descriptor)


@pytest.mark.parametrize("long_index", [False, True])
def test_htslib_explicit_index_paths_are_checked_separately(
    tmp_path, monkeypatch, long_index
):
    executable = tmp_path / "samtools.exe"
    executable.write_bytes(b"OS resource boundary fixture")
    executable.chmod(0o755)
    monkeypatch.setattr(windows_native_paths, "is_windows_host", lambda: True)
    monkeypatch.setattr(windows_native_paths, "ansi_encoding", lambda: "cp1252")
    monkeypatch.setattr(windows_native_paths, "read_manifests", lambda _path: {})
    output = "D:\\" + "folder\\" * 22 + "reads.bam"
    index = "D:\\" + "folder\\" * (50 if long_index else 22) + "reads.bam.bai"
    command = [str(executable), "sort", "-o", f"{output}##idx##{index}"]
    if long_index:
        with pytest.raises(WGSExtractError) as failed:
            windows_native_paths.validate_native_paths(command)
        assert index in str(failed.value)
    else:
        windows_native_paths.validate_native_paths(command)

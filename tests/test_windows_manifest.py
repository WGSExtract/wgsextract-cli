"""Manifest build regressions; exercise PE resources on Windows."""

import shutil
import struct
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packaging/windows"))
from windows_manifest import (  # noqa: E402
    embed,
    has_path_settings,
    merge_manifest,
    read_manifests,
    verify_binary_unchanged,
)


def test_path_manifest_preserves_segment_heap_and_execution_level():
    original = b'<assembly xmlns="urn:schemas-microsoft-com:asm.v1" manifestVersion="1.0"><application xmlns="urn:schemas-microsoft-com:asm.v3"><windowsSettings><heapType xmlns="http://schemas.microsoft.com/SMI/2020/WindowsSettings">SegmentHeap</heapType></windowsSettings></application><trustInfo xmlns="urn:schemas-microsoft-com:asm.v3"><security><requestedPrivileges><requestedExecutionLevel level="asInvoker" uiAccess="false"/></requestedPrivileges></security></trustInfo></assembly>'
    merged = merge_manifest(original)
    assert has_path_settings(merged)
    root = ET.fromstring(merged)
    assert (
        root.findtext(
            ".//{http://schemas.microsoft.com/SMI/2020/WindowsSettings}heapType"
        )
        == "SegmentHeap"
    )
    level = root.find(".//{urn:schemas-microsoft-com:asm.v3}requestedExecutionLevel")
    assert level is not None and level.attrib == {
        "level": "asInvoker",
        "uiAccess": "false",
    }
    assert merge_manifest(merged) == merged


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PE resources")
def test_embedding_preserves_real_tool_code_and_all_manifest_languages(tmp_path):
    source = Path(sys.prefix, "Library", "bin", "bcftools.exe")
    assert source.is_file(), (
        "Run packaging checks in the locked native Windows environment"
    )
    destination = tmp_path / "bcftools.exe"
    shutil.copyfile(source, destination)
    before = destination.read_bytes()
    languages = read_manifests(destination).keys()
    embed(destination)
    actual = read_manifests(destination)
    assert actual.keys() == (languages or {0})
    assert all(has_path_settings(value) for value in actual.values())
    verify_binary_unchanged(before, destination.read_bytes())


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PE resources")
@pytest.mark.parametrize("part", ["code", "header", "overlay"])
def test_binary_comparison_rejects_non_resource_changes(part):
    source = Path(sys.prefix, "Library", "bin", "bcftools.exe")
    assert source.is_file()
    before = source.read_bytes()
    changed = bytearray(before)
    pe = struct.unpack_from("<I", changed, 0x3C)[0]
    if part == "code":
        optional_size = struct.unpack_from("<H", changed, pe + 20)[0]
        table = pe + 24 + optional_size
        raw = struct.unpack_from("<I", changed, table + 20)[0]
        changed[raw] ^= 1
    elif part == "header":
        changed[pe + 16] ^= 1
    else:
        changed.extend(b"unexpected overlay")
    with pytest.raises(ValueError):
        verify_binary_unchanged(before, bytes(changed))


def test_path_qualification_needs_only_the_build_python():
    import subprocess

    script = Path(__file__).resolve().parents[1] / "packaging/windows/native_paths.py"
    subprocess.run([sys.executable, "-S", str(script), "--help"], check=True)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PE resources")
@pytest.mark.parametrize("long_path", [False, True], ids=["unicode", "long"])
def test_2989_2990_vcf_sort_new_copy_with_rebuilt_tools(
    tmp_path, monkeypatch, long_path
):
    import gzip

    from wgsextract_cli.core.windows_native_paths import long_path_environment
    from wgsextract_cli.main import main

    environment = long_path_environment()
    if long_path and (environment is None or not environment[1]):
        pytest.skip("Long Windows paths are not enabled")
    # Use private copies with the same manifest step as the package build.
    monkeypatch.chdir(tmp_path)
    for name in ("bcftools.exe", "tabix.exe"):
        tool = tmp_path / name
        shutil.copyfile(Path(sys.prefix, "Library", "bin", name), tool)
        embed(tool)
        assert Path(shutil.which(name) or "").samefile(tool)

    folder = tmp_path / "résumé_日本_данные"
    if long_path:
        folder = tmp_path / ("a" * 90) / ("b" * 90) / ("c" * 90)
    folder.mkdir(parents=True)
    source = folder / ("calls.vcf" if long_path else "échantillon.vcf")
    header = b"##fileformat=VCFv4.2\n##contig=<ID=1,length=100>\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
    first = b"1\t1\t.\tA\tC\t.\tPASS\t.\n"
    second = b"1\t2\t.\tA\tG\t.\tPASS\t.\n"
    source.write_bytes(header + second + first)
    main(["vcf", "sort", "--input", str(source), "--new-copy", "--threads", "1"])
    assert source.read_bytes() == header + second + first
    output = source.with_name(source.stem + "_sorted.vcf.gz")
    with gzip.open(output) as stream:
        assert (
            b"".join(line for line in stream if not line.startswith(b"#"))
            == first + second
        )
    assert Path(f"{output}.tbi").is_file()

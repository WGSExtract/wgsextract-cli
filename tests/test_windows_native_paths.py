"""Windows tool-path admission reflects the executable's manifest capabilities."""

import json
import os
import sys
from contextlib import suppress
from pathlib import Path

import pytest

from wgsextract_cli.core import runtime, windows_native_paths
from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.results import CommandResult, collecting

MANIFEST = b'<assembly xmlns="urn:schemas-microsoft-com:asm.v1"><application xmlns="urn:schemas-microsoft-com:asm.v3"><windowsSettings><activeCodePage xmlns="http://schemas.microsoft.com/SMI/2019/WindowsSettings">UTF-8</activeCodePage><longPathAware xmlns="http://schemas.microsoft.com/SMI/2016/WindowsSettings">true</longPathAware></windowsSettings></application></assembly>'


@pytest.fixture
def managed(tmp_path, monkeypatch):
    monkeypatch.setenv("PIXI_PREFIX", str(tmp_path))
    monkeypatch.setattr(runtime, "is_windows_host", lambda: True)
    monkeypatch.setattr(windows_native_paths, "needs_utf8", lambda path: "日本" in path)
    monkeypatch.setattr(windows_native_paths, "read_manifests", lambda _path: {})
    monkeypatch.setattr(
        windows_native_paths, "long_path_environment", lambda: (19045, True)
    )

    meta = tmp_path / "conda-meta"
    meta.mkdir()

    def executable(name):
        tool = tmp_path / f"{name}.exe"
        tool.write_bytes(b"OS resource boundary fixture")
        tool.chmod(0o755)
        (meta / f"{name}-1-wgse_0.json").write_text(
            json.dumps(
                {
                    "name": name,
                    "files": [tool.name],
                    "url": f"https://github.com/WGSExtract/wgsextract-cli/releases/download/windows-tools-15/{name}-1-wgse_0.conda",
                }
            ),
            encoding="utf-8",
        )
        return str(tool)

    return executable


@pytest.mark.skipif(sys.platform != "win32", reason="Windows code page conversion")
def test_windows_code_pages():
    assert not windows_native_paths.needs_utf8("€", 936)
    assert not windows_native_paths.needs_utf8("résumé", 1252)
    assert windows_native_paths.needs_utf8("日本", 1252)
    assert not windows_native_paths.needs_utf8("日本", 65001)


def test_2989_2990_legacy_native_build_names_path_and_workaround(managed):
    executable = managed("bcftools")
    source = r"D:\日本\calls.vcf"

    with pytest.raises(WGSExtractError) as failed:
        windows_native_paths.validate_native_paths([str(executable), "view", source])

    assert source in str(failed.value)
    assert "bcftools" in str(failed.value)
    assert "short" in str(failed.value) and "ASCII" in str(failed.value)


@pytest.mark.parametrize(
    ("environment", "path", "warning"),
    [
        ((19045, True), "日本/" * 100, None),
        ((19045, False), "a/" * 130, "LongPathsEnabled"),
        ((17763, True), "a/" * 130, None),
        ((17763, True), "日本/", "UTF-8"),
        ((17763, False), "résumé/", None),
        ((14392, True), "a/" * 130, "1607"),
        (None, "a/" * 130, None),
    ],
)
def test_manifested_native_build_warns_once_per_run(
    managed, monkeypatch, environment, path, warning
):
    executable = managed("samtools")
    monkeypatch.setattr(windows_native_paths, "read_manifests", lambda _: {0: MANIFEST})
    monkeypatch.setattr(
        windows_native_paths, "long_path_environment", lambda: environment
    )
    for _ in range(2):
        with collecting(result := CommandResult(command="reads sort")):
            for _ in range(2):
                windows_native_paths.validate_native_paths(
                    [executable, "view", f"D:/{path}calls.bam"]
                )
            if warning is None:
                assert not result.warnings
            else:
                (item,) = result.warnings
                assert warning in item.message
                if warning == "UTF-8":
                    assert (
                        "1903" in item.message
                        and "LongPathsEnabled" not in item.message
                    )
                else:
                    assert "administrator" in item.message and "shorter" in item.message


@pytest.mark.parametrize(
    "record",
    [
        None,
        {"url": "https://example.org/tool.conda", "files": ["samtools.exe"]},
        {
            "url": "https://github.com/WGSExtract/wgsextract-cli/releases/download/windows-tools-15/other.conda",
            "files": ["other.exe"],
        },
    ],
)
def test_unrelated_active_environment_is_not_managed(managed, tmp_path, record):
    executable = managed("samtools")
    metadata = next((tmp_path / "conda-meta").glob("*.json"))
    if record is None:
        metadata.unlink()
    else:
        metadata.write_text(json.dumps(record), encoding="utf-8")
    windows_native_paths.validate_native_paths(
        [executable, "view", "D:/" + "日本/" * 100 + "calls.bam"]
    )


def test_ascii_paths_do_not_read_executable_resources(managed, monkeypatch):
    executable = managed("bcftools")

    def no_resource_read(_path: Path):
        pytest.fail("ordinary ASCII paths should not probe the executable manifest")

    monkeypatch.setattr(windows_native_paths, "read_manifests", no_resource_read)
    windows_native_paths.validate_native_paths(
        [str(executable), "view", r"D:\calls.vcf"]
    )


def test_refused_native_path_closes_unlaunched_stderr_pipe(managed, monkeypatch):
    from wgsextract_cli.core.utils import run_command

    executable = managed("bcftools")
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
def test_htslib_explicit_index_paths_are_checked_separately(managed, long_index):
    executable = managed("samtools")
    output = "D:\\" + "folder\\" * 22 + "reads.bam"
    index = "D:\\" + "folder\\" * (50 if long_index else 22) + "reads.bam.bai"
    command = [str(executable), "sort", "-o", f"{output}##idx##{index}"]
    if long_index:
        with pytest.raises(WGSExtractError) as failed:
            windows_native_paths.validate_native_paths(command)
        assert index in str(failed.value)
    else:
        windows_native_paths.validate_native_paths(command)


def test_unmanaged_and_unrecognised_executables_are_silent(
    managed, monkeypatch, tmp_path
):
    path = "D:/" + "日本/" * 100 + "reads.bam"

    def no_probe(_path):
        pytest.fail("unmanaged executables must not be probed")

    monkeypatch.setattr(windows_native_paths, "read_manifests", no_probe)
    windows_native_paths.validate_native_paths([managed("bwa-mem2.custom"), path])
    monkeypatch.setenv("PIXI_PREFIX", str(tmp_path / "other"))
    windows_native_paths.validate_native_paths([managed("samtools"), path])


def test_legacy_build_allows_ambiguous_arguments(managed):
    path = "D:/" + "日本/" * 100 + "reads.bam"
    windows_native_paths.validate_native_paths(
        [
            managed("samtools"),
            "view",
            f"{path},{path}",
            f"{path};{path}",
            f"{path}==1",
            f"@RG\\tSM:{path}",
            f"--file={path}",
            "https://example.org/" + path,
            "-",
            f"{path}|",
            r"\\?\D:\日本\reads.bam",
            r"\\.\pipe\日本",
            "日本.bam",
        ]
    )


@pytest.mark.parametrize("prefix", ["D:/", "//server/share/"])
def test_legacy_tool_refuses_at_260_utf16_units(managed, prefix):
    executable = managed("bwa-mem2.avx2")
    path = prefix + "a" * (259 - len(prefix))
    windows_native_paths.validate_native_paths([executable, path])
    with pytest.raises(WGSExtractError):
        windows_native_paths.validate_native_paths([executable, path + "b"])
    with pytest.raises(WGSExtractError):
        windows_native_paths.validate_native_paths([executable, path[:-1] + "😀"])


def _convert_command(monkeypatch, source, ref, output):
    from contextlib import nullcontext

    from wgsextract_cli.commands.reads import files

    class Captured(Exception):
        pass

    def record(command):
        raise Captured(command)

    base = files.BaseArgs("1", None, "D:/", ["-T", ref], ref)
    monkeypatch.setattr(files, "base_args", lambda *a, **kw: base)
    for name in (
        "verify_dependencies",
        "log_dependency_info",
        "preflight_resources",
        "print_warning",
        "guard_alignment_output",
    ):
        monkeypatch.setattr(files, name, lambda *a, **kw: None)
    monkeypatch.setattr(files, "samtools_cram_executable", lambda *a, **kw: "samtools")
    monkeypatch.setattr(files, "staged_alignment_output", lambda _: nullcontext(output))
    monkeypatch.setattr(files, "run_command", record)
    with pytest.raises(Captured) as caught:
        files.run_to_cram(files.ReadsConvertParams(to="cram", input=Path(source)))
    return caught.value.args[0]


def _merge_commands(monkeypatch, tmp_path, output):
    from argparse import Namespace
    from contextlib import nullcontext

    from wgsextract_cli.core import staged_alignment

    commands = []

    class Captured(Exception):
        pass

    def record(command, **kwargs):
        commands.append(command)
        if len(commands) == 2:
            raise Captured
        return nullcontext()

    (tmp_path / "parts.json").write_text(
        '{"parts":[{"name":"a.bam"},{"name":"b.bam"}]}', encoding="utf-8"
    )
    monkeypatch.setattr(staged_alignment, "managed_process", record)
    with pytest.raises(Captured):
        staged_alignment._merge(
            Namespace(
                workspace=tmp_path,
                samtools="samtools",
                threads="1",
                compression_threads="1",
                format="BAM",
                output=output,
            )
        )
    return commands


def _qc_commands(monkeypatch, tmp_path, source):
    from io import BytesIO
    from types import SimpleNamespace

    from wgsextract_cli.commands.qc import targets

    commands = []

    def record(command, **kwargs):
        commands.append(command)
        return SimpleNamespace(stdout=BytesIO(), wait=lambda: 0, poll=lambda: 0)

    monkeypatch.setattr(targets, "alignment_index", lambda path: path + ".bai")
    monkeypatch.setattr(targets, "popen", record)
    targets.target_depths(
        source,
        None,
        tmp_path / "targets.bed",
        [targets.BedTarget("gene", "chr1", 0, 10)],
        {"chr1": 10},
    )
    return commands


@pytest.mark.parametrize(
    ("folder_length", "length", "manifested"),
    [(130, 145, False), (130, 250, False), (130, 259, False), (250, 280, True)],
)
def test_native_command_paths_at_windows_boundaries(
    managed, monkeypatch, tmp_path, folder_length, length, manifested
):
    from wgsextract_cli.commands._extract_helpers import _fastq_stages
    from wgsextract_cli.commands.alignment.output import _sort_and_mark_stages
    from wgsextract_cli.commands.alignment.reads import long_read_fastq_command
    from wgsextract_cli.commands.call.contig_calling import _pipeline
    from wgsextract_cli.core.alignment.samtools_commands import (
        get_sam_sort_cmd,
        written_index,
    )

    if manifested:
        monkeypatch.setattr(
            windows_native_paths, "read_manifests", lambda _: {0: MANIFEST}
        )
    tools = {name: managed(name) for name in ("samtools", "bcftools")}
    folder = "D:/" + "d" * (folder_length - 3)

    def path(suffix):
        return folder + "/" + "s" * (length - folder_length - 1 - len(suffix)) + suffix

    # Include the sidecar in the limit. samtools also derives a .tmp prefix.
    bam = path(".bam.bai").removesuffix(".bai")
    cram = path(".cram.crai").removesuffix(".crai")
    assert len(written_index(bam)) == len(written_index(cram)) == length
    ref = path(".fa")
    commands = [
        get_sam_sort_cmd(bam, "1", "1G", write_index=True),
        _convert_command(monkeypatch, path(".bam"), ref, cram),
        *_merge_commands(monkeypatch, tmp_path, bam),
        *_sort_and_mark_stages(bam, threads="1", memory="1G", fmt="BAM", ref=ref),
        long_read_fastq_command(path(".bam")),
        *_fastq_stages(
            path(".bam"),
            path("_1.fq"),
            path("_2.fq"),
            threads="1",
            memory="1G",
            temporary=folder,
            singletons=path("_s.fq"),
        ),
        *_pipeline(
            path(".bam"),
            ref,
            path(".vcf.gz"),
            threads="1",
            region_args=[],
            profile=[],
            call_args=[],
            indels=False,
        ),
        *_qc_commands(monkeypatch, tmp_path, bam),
    ]
    for tool, *args in commands:
        windows_native_paths.validate_native_paths([tools[tool], *map(str, args)])

"""Windows path diagnostics reflect the managed tool's own manifest."""

import json
import os
import sys
from pathlib import Path, PureWindowsPath

import pytest

from wgsextract_cli.core import runtime, windows_arm64, windows_native_paths
from wgsextract_cli.core.results import CommandResult, collecting, fail_from_exception

MANIFEST = b'<assembly xmlns="urn:schemas-microsoft-com:asm.v1"><application xmlns="urn:schemas-microsoft-com:asm.v3"><windowsSettings><activeCodePage xmlns="http://schemas.microsoft.com/SMI/2019/WindowsSettings">UTF-8</activeCodePage><longPathAware xmlns="http://schemas.microsoft.com/SMI/2016/WindowsSettings">true</longPathAware></windowsSettings></application></assembly>'


@pytest.fixture
def installed_tool(tmp_path, monkeypatch):
    monkeypatch.setenv("PIXI_PREFIX", str(tmp_path))
    monkeypatch.setattr(runtime, "is_windows_host", lambda: True)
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


@pytest.fixture
def managed(installed_tool, monkeypatch):
    monkeypatch.setattr(windows_native_paths, "needs_utf8", lambda path: "日本" in path)
    return installed_tool


@pytest.mark.skipif(sys.platform != "win32", reason="Windows code page conversion")
def test_windows_code_pages():
    assert not windows_native_paths.needs_utf8("€", 936)
    assert not windows_native_paths.needs_utf8("résumé", 1252)
    assert windows_native_paths.needs_utf8("日本", 1252)
    assert not windows_native_paths.needs_utf8("日本", 65001)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows registry")
def test_missing_long_paths_value_keeps_os_build(monkeypatch):
    import winreg

    def missing(key, name):
        assert name == "LongPathsEnabled"
        raise FileNotFoundError

    monkeypatch.setattr(winreg, "QueryValueEx", missing)
    windows_native_paths.long_path_environment.cache_clear()
    try:
        assert windows_native_paths.long_path_environment() == (
            sys.getwindowsversion().build,
            False,
        )
    finally:
        windows_native_paths.long_path_environment.cache_clear()


def test_2989_2990_legacy_native_build_names_path_and_workaround(
    managed, caplog, drive
):
    executable = managed("bcftools")
    source = str(drive / "日本.vcf")
    Path(source).touch()
    Path(source + ".gz").touch()

    with collecting(result := CommandResult(command="vcf sort")):
        for _ in range(2):
            windows_native_paths.validate_native_paths([executable, "view", source])
        windows_native_paths.validate_native_paths([executable, "view", source + ".gz"])
    assert len(result.warnings) == 2
    assert [r.message for r in caplog.records] == [w.message for w in result.warnings]
    message = result.warnings[0].message
    assert source in message and "bcftools" in message
    assert "wrong or missing" in message and "plain English letters" in message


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
    for _ in range(2 if warning is not None else 1):
        with collecting(result := CommandResult(command="reads sort")):
            for _ in range(2 if warning is not None else 1):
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
    command = [executable, "view", "D:/" + "日本/" * 100 + "calls.bam"]
    with collecting(result := CommandResult(command="inspect")):
        windows_native_paths.validate_native_paths(command)
        assert not result.warnings
        # The same prefix can finish installing after the first probe.
        managed("samtools")
        windows_native_paths.validate_native_paths(command)
        assert len(result.warnings) == 1


def test_ascii_paths_do_not_read_executable_resources(managed, monkeypatch):
    executable = managed("bcftools")

    def no_resource_read(_path: Path):
        pytest.fail("ordinary ASCII paths should not probe the executable manifest")

    monkeypatch.setattr(windows_native_paths, "read_manifests", no_resource_read)
    windows_native_paths.validate_native_paths(
        [str(executable), "view", r"D:\calls.vcf"]
    )


@pytest.mark.parametrize("components", [22, 35, 50])
def test_htslib_explicit_index_paths_are_checked_separately(managed, components):
    executable = managed("samtools")
    output = "D:\\" + "folder\\" * 22 + "reads.bam"
    # On POSIX a backslash would make this a single oversized filename.
    index = "D:/" + "folder/" * components + "reads.bam.bai"
    command = [str(executable), "sort", "-o", f"{output}##idx##{index}"]
    with collecting(result := CommandResult(command="reads sort")):
        windows_native_paths.validate_native_paths(command)
    filename = PureWindowsPath(index)
    expected = {22: [], 35: [str(filename)], 50: [str(filename.parent)]}
    assert [w.details["path"] for w in result.warnings] == expected[components]


def test_unmanaged_and_unrecognised_executables_are_silent(
    managed, monkeypatch, tmp_path
):
    path = "D:/" + "日本/" * 100 + "reads.bam"

    def no_probe(_path):
        pytest.fail("unmanaged executables must not be probed")

    monkeypatch.setattr(windows_native_paths, "read_manifests", no_probe)
    with collecting(result := CommandResult(command="inspect")):
        windows_native_paths.validate_native_paths([managed("bwa-mem2.custom"), path])
        monkeypatch.setenv("PIXI_PREFIX", str(tmp_path / "other"))
        windows_native_paths.validate_native_paths([managed("samtools"), path])
    assert not result.warnings


def test_legacy_build_allows_ambiguous_arguments(managed, caplog):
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
    assert not caplog.records


@pytest.mark.parametrize("prefix", ["D:/", "//server/share/"])
def test_legacy_tool_warns_at_260_utf16_units(managed, prefix):
    executable = managed("bwa-mem2.avx2")
    path = prefix + "a" * (259 - len(prefix))
    with collecting(result := CommandResult(command="reads align")):
        windows_native_paths.validate_native_paths([executable, path])
        assert not result.warnings
        windows_native_paths.validate_native_paths(
            [executable, path + "b", path[:-1] + "😀"]
        )
    assert len(result.warnings) == 2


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
    [(130, 250, False), (130, 259, False), (250, 280, True)],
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
    with collecting(result := CommandResult(command="test")):
        for tool, *args in commands:
            windows_native_paths.validate_native_paths([tools[tool], *map(str, args)])
    assert not result.warnings


@pytest.mark.parametrize("output", [False, True])
def test_legacy_tool_cannot_read_or_overwrite_an_existing_alias(
    managed, monkeypatch, output, caplog, drive
):
    from wgsextract_cli.core.errors import WGSExtractError
    from wgsextract_cli.core.utils import run_command

    folder = drive / "日本"
    folder.mkdir()
    intended = str(folder / "file.bam")
    if not output:
        Path(intended).touch()
    other = "D:/other/file.bam"
    monkeypatch.setattr(windows_native_paths, "ansi_alias", lambda *_: other)
    # The stand-in samtools isn't a real program, which ARM64 checks first.
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: 0x8664)
    command = [managed("samtools"), "view", *(["-o"] if output else []), intended]
    with collecting(result := CommandResult(command="reads convert")):
        with pytest.raises(WGSExtractError) as error:
            run_command(command, check=False, capture_output=True)
        fail_from_exception(result, error.value)
    assert caplog.text.count("wrong file") == 1
    if output:
        assert "output folder" in str(error.value)
        assert "copy or rename" not in str(error.value).lower()
    else:
        assert "Copy or rename" in str(error.value)
    assert intended in str(error.value) and other in str(error.value)
    assert "wrong file" in str(error.value)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows best-fit mapping")
def test_best_fit_needs_an_existing_alternative(tmp_path, installed_tool):
    import ctypes

    if ctypes.windll.kernel32.GetACP() != 1252:
        pytest.skip("This mapping is specific to Windows code page 1252")
    intended = str(tmp_path / "ā.sam")
    assert windows_native_paths.needs_utf8(str(intended))
    assert windows_native_paths.ansi_alias(intended) is None
    other = tmp_path / "a.sam"
    other.touch()
    assert windows_native_paths.ansi_alias(intended) == str(other)
    assert windows_native_paths.ansi_alias("ā.sam", tmp_path) is None
    Path(intended).touch()
    assert windows_native_paths.ansi_alias("ā.sam", tmp_path) == "a.sam"
    Path(intended).unlink()
    Path(intended).hardlink_to(other)
    with collecting(result := CommandResult(command="inspect")):
        windows_native_paths.validate_native_paths(
            [installed_tool("samtools"), "view", "ā.sam"], cwd=tmp_path
        )
    assert not result.warnings


def test_relative_warning_requires_a_file_in_the_child_cwd(managed, tmp_path):
    cwd = tmp_path / "data"
    cwd.mkdir()
    source = cwd / "日本.vcf.gz"
    source.touch()
    tool = managed("bcftools")
    with collecting(result := CommandResult(command="qc segments")):
        windows_native_paths.validate_native_paths(
            [tool, "view", "-s", "日本", source.name], cwd=tmp_path
        )
        assert not result.warnings
        windows_native_paths.validate_native_paths(
            [tool, "view", "-s", "日本", source.name], cwd=cwd
        )
    (warning,) = result.warnings
    assert source.name in warning.message and "Copy or rename" in warning.message


@pytest.fixture
def drive(tmp_path, monkeypatch):
    if sys.platform == "win32":
        return tmp_path
    # Exercise Windows argument parsing with real files on POSIX, too.
    monkeypatch.chdir(tmp_path)
    root = Path("D:/data")
    root.mkdir(parents=True)
    return root


@pytest.mark.parametrize("separator", [",", ";", "="])
def test_punctuation_in_an_existing_folder_does_not_hide_paths(
    managed, drive, separator
):
    folder = drive / f"日本{separator} 2024"
    folder.mkdir()
    source = folder / "calls.vcf.gz"
    source.touch()
    with collecting(result := CommandResult(command="inspect")):
        windows_native_paths.validate_native_paths(
            [managed("bcftools"), "view", str(source)]
        )
    (warning,) = result.warnings
    assert str(source) in warning.message


def test_unwritten_path_with_punctuation_still_checks_for_a_collision(
    managed, drive, monkeypatch
):
    from wgsextract_cli.core.errors import WGSExtractError

    folder = drive / "日本, 2024"
    folder.mkdir()
    target = folder / "new.vcf.gz"
    monkeypatch.setattr(windows_native_paths, "ansi_alias", lambda *_: "other.vcf.gz")
    with pytest.raises(WGSExtractError, match="wrong file"):
        windows_native_paths.validate_native_paths(
            [managed("bcftools"), "view", "-o", str(target)]
        )


def test_flagstat_reference_option_warns_about_the_file(managed, drive):
    ref = drive / "日本.fa"
    ref.touch()
    with collecting(result := CommandResult(command="inspect")):
        windows_native_paths.validate_native_paths(
            [managed("samtools"), "flagstat", "--input-fmt-option", f"reference={ref}"]
        )
    (warning,) = result.warnings
    assert warning.details["path"] == str(ref)


def test_collision_reason_survives_a_private_cohort_error(
    managed, monkeypatch, tmp_path
):
    import shutil

    from wgsextract_cli.commands.cohort_vcf import _bcf
    from wgsextract_cli.core.errors import UsageError

    tool = managed("bcftools")
    monkeypatch.setattr(shutil, "which", lambda *a, **kw: tool)
    monkeypatch.setattr(windows_native_paths, "ansi_alias", lambda *_: "other.fa")
    with collecting(result := CommandResult(command="cohort")):
        with pytest.raises(UsageError) as failed:
            _bcf(tmp_path, "norm", "-f", "D:/日本.fa", label="sample")
        fail_from_exception(result, failed.value)
    assert result.error and "normalization failed" in result.error.message
    assert "wrong file" in result.error.message
    assert "日本" not in result.error.message and "other.fa" not in result.error.message


@pytest.mark.parametrize("problem", ["folder", "filename", "staging"])
def test_staged_paths_suggest_the_right_output_change(managed, drive, problem):
    folder = drive
    if problem == "folder":
        folder /= "日本"
    elif problem == "staging":
        while len(str(folder)) < 220:
            folder /= "component"
    folder.mkdir(parents=True, exist_ok=True)
    name = "日本" if problem == "filename" else "calls"
    tool = managed("bcftools")
    with collecting(result := CommandResult(command="vcf sort")):
        for token in ("a", "b"):
            if problem == "folder":
                name = f"calls-{token}"
            staged = folder / f".{name}.{token * 32}.partial.vcf.gz"
            windows_native_paths.validate_native_paths(
                [tool, "sort", "-o", str(staged)]
            )
    (warning,) = result.warnings
    assert ".partial" not in warning.message and "Copy or rename" not in warning.message
    if problem == "filename":
        assert "output name" in warning.message and "日本.vcf.gz" in warning.message
    else:
        assert "output folder" in warning.message


@pytest.mark.skipif(sys.platform != "win32", reason="Windows best-fit mapping")
@pytest.mark.parametrize("link", ["hardlink", "junction"])
def test_absolute_alias_to_same_file_is_allowed(tmp_path, link, installed_tool):
    import ctypes

    if ctypes.windll.kernel32.GetACP() != 1252:
        pytest.skip("This mapping is specific to Windows code page 1252")
    folder = tmp_path / "a"
    folder.mkdir()
    actual = folder / "data.sam"
    actual.touch()
    intended = tmp_path / "ā" / actual.name
    if link == "junction":
        from _winapi import CreateJunction

        CreateJunction(str(folder), str(intended.parent))
    else:
        intended.parent.mkdir()
        intended.hardlink_to(actual)
    assert intended.samefile(actual)
    assert windows_native_paths.needs_utf8(str(intended))
    with collecting(result := CommandResult(command="inspect")):
        tool = installed_tool("samtools")
        windows_native_paths.validate_native_paths([tool, "view", str(intended)])
        if link == "junction":
            output = intended.with_name("new.bam")
            windows_native_paths.validate_native_paths(
                [tool, "view", "-o", str(output)]
            )
    assert not result.warnings


@pytest.mark.parametrize("index", ["absent", "source", "alias", "different", "linked"])
def test_hardlinked_alignment_checks_index_identity(
    managed, tmp_path, monkeypatch, index
):
    source, other = tmp_path / "日本.bam", tmp_path / "a.bam"
    source.touch()
    other.hardlink_to(source)
    first, second = Path(f"{source}.bai"), Path(f"{other}.bai")
    if index in {"source", "different", "linked"}:
        first.touch()
    if index in {"alias", "different"}:
        second.touch()
    if index == "linked":
        second.hardlink_to(first)
    monkeypatch.setattr(windows_native_paths, "ansi_alias", lambda *_: other.name)
    with collecting(result := CommandResult(command="inspect")):
        windows_native_paths.validate_native_paths(
            [managed("samtools"), "view", source.name], cwd=tmp_path
        )
    if index in {"source", "alias", "different"}:
        (warning,) = result.warnings
        assert "index" in warning.message
    else:
        assert not result.warnings


def test_unverifiable_file_identity_keeps_collision_stop(
    managed, tmp_path, monkeypatch
):
    from wgsextract_cli.core.errors import WGSExtractError

    original = Path.stat

    def denied(path, *args, **kwargs):
        if path.name == "a.bam":
            raise PermissionError
        return original(path, *args, **kwargs)

    (tmp_path / "日本.bam").touch()
    (tmp_path / "a.bam").touch()
    monkeypatch.setattr(windows_native_paths, "ansi_alias", lambda *_: "a.bam")
    monkeypatch.setattr(Path, "stat", denied)
    with pytest.raises(WGSExtractError, match="wrong file"):
        windows_native_paths.validate_native_paths(
            [managed("samtools"), "view", "日本.bam"], cwd=tmp_path
        )


@pytest.mark.parametrize("sidecar", [False, True])
def test_zero_file_ids_do_not_prove_identity(managed, tmp_path, monkeypatch, sidecar):
    from wgsextract_cli.core.errors import WGSExtractError

    first, other = tmp_path / "日本.bam", tmp_path / "a.bam"
    first.touch()
    if sidecar:
        other.hardlink_to(first)
        first, other = Path(f"{first}.bai"), Path(f"{other}.bai")
        first.touch()
    other.touch()
    original = Path.stat

    def no_id(path, *args, **kwargs):
        info = original(path, *args, **kwargs)
        if path in (first, other):
            return os.stat_result((info.st_mode, 0, *info[2:]))
        return info

    monkeypatch.setattr(Path, "stat", no_id)
    monkeypatch.setattr(windows_native_paths, "ansi_alias", lambda *_: "a.bam")
    command = [managed("samtools"), "view", "日本.bam"]
    with collecting(result := CommandResult(command="inspect")):
        if sidecar:
            windows_native_paths.validate_native_paths(command, cwd=tmp_path)
            assert any("index" in w.message for w in result.warnings)
        else:
            with pytest.raises(WGSExtractError, match="wrong file"):
                windows_native_paths.validate_native_paths(command, cwd=tmp_path)

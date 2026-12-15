import os
import shlex
import stat
import subprocess
import sys
import threading
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from typing import Any, cast

import pytest

from tests.fakes.in_process_cli import run_cli_in_process
from tests.home_isolation import state_directory_setting
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import cached_lazy_parser
from wgsextract_cli.cli import parser as cli_parser
from wgsextract_cli.commands._extract_helpers import cleanup_files, derive_output_path
from wgsextract_cli.core import config, paths, tool_commands
from wgsextract_cli.core.alignment import samtools_commands as samtools_commands
from wgsextract_cli.core.paths import (
    absolute_path,
    append_suffix,
    expand_path,
    java_local_path,
    sqlite_readonly_uri,
    windows_local_app_dir,
)
from wgsextract_cli.core.ref_library.assets import input_stem, reference_dict_path
from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
from wgsextract_cli.core.utils import (
    WGSExtractError,
    _normalize_subprocess_cmd,
    popen,
    run_command,
)
from wgsextract_cli.core.variant_files import ensure_vcf_prepared, verify_paths_exist

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")
_PARSER_LOCK = threading.Lock()
_REAL_BUILD_PARSER = cli_parser.build_parser


def test_is_cloud_offline_treats_unavailable_windows_attributes_as_clear() -> None:
    info = cast(
        os.stat_result, SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=None)
    )
    assert not paths.is_cloud_offline(info)


def test_1682_sqlite_unc_uri_puts_the_share_in_the_path() -> None:
    database = PureWindowsPath(r"\\server\share\GTEx #100%.sqlite")
    assert sqlite_readonly_uri(database, immutable=True) == (
        "file:////server/share/GTEx%20%23100%25.sqlite?mode=ro&immutable=1"
    )


def test_2645_sqlite_readonly_uri_defaults_to_immutable(tmp_path: Path) -> None:
    database = tmp_path / "variants.sqlite"
    assert sqlite_readonly_uri(database).endswith("?mode=ro&immutable=1")
    assert sqlite_readonly_uri(database, immutable=False).endswith("?mode=ro")


@pytest.mark.parametrize(
    ("platform", "path", "expected"),
    [
        ("win32", "R:/Reference genome/ref.fa", r"R:\Reference genome\ref.fa"),
        ("win32", "R:/work/../ref.fa", r"R:\ref.fa"),
        ("win32", "//server/share/ref.fa", r"\\server\share\ref.fa"),
        ("win32", "relative/ref.fa", r"relative\ref.fa"),
        ("win32", "gs://bucket/ref.fa", "gs://bucket/ref.fa"),
        ("win32", "file:///R:/ref.fa", "file:///R:/ref.fa"),
        ("win32", "file:/R:/ref.fa", "file:/R:/ref.fa"),
        ("linux", "R:/ref.fa", "R:/ref.fa"),
        ("darwin", "/data/reference genome/ref.fa", "/data/reference genome/ref.fa"),
    ],
)
def test_java_local_paths_preserve_uris_and_non_windows_paths(
    monkeypatch, platform, path, expected
):
    monkeypatch.setattr(paths, "sys", SimpleNamespace(platform=platform))
    assert java_local_path(path) == expected


class FilePath(os.PathLike[str]):
    def __init__(self, path: Path) -> None:
        self.path = path

    def __fspath__(self) -> str:
        return str(self.path)


@pytest.mark.parametrize(
    "extension", [".vcf.gz", ".vcf.bgz", ".fa.gz", ".fasta.gz", ".tsv.gz", ".bam"]
)
def test_compound_output_stems_keep_sample_dots(tmp_path: Path, extension: str) -> None:
    source = FilePath(tmp_path / f"HG002.chr20{extension.upper()}")
    assert derive_output_path(source, tmp_path, "_result.txt") == str(
        tmp_path / "HG002.chr20_result.txt"
    )
    assert input_stem(source) == "HG002.chr20"


def test_pathlike_reference_and_sidecars(tmp_path: Path) -> None:
    fasta = tmp_path / "hg38.fa.gz"
    fasta.touch()
    append_suffix(fasta, ".fai").write_text(
        "chr1\t248956422\t0\t60\t61\n", encoding="utf-8"
    )
    dictionary = tmp_path / "hg38.dict"
    dictionary.touch()

    library = ReferenceLibrary(FilePath(fasta), skip_full_search=True)
    assert library.fasta == str(fasta)
    assert library.fai == str(fasta) + ".fai"
    assert library.dict_file == str(dictionary)
    assert reference_dict_path(FilePath(fasta)) == str(dictionary)
    verify_paths_exist({"--ref": FilePath(fasta)})
    with pytest.raises(WGSExtractError, match="directory"):
        verify_paths_exist({"--input": FilePath(tmp_path)})


def test_pathlike_vcf_reuses_appended_csi(tmp_path: Path) -> None:
    vcf = tmp_path / "sample.chr20.vcf.bgz"
    vcf.touch()
    append_suffix(vcf, ".csi").touch()
    assert ensure_vcf_prepared(FilePath(vcf)) == str(vcf)
    assert not (tmp_path / "sample.chr20.vcf.csi").exists()


def test_samtools_pathlike_commands_and_alternate_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(samtools_commands, "_use_sambamba", lambda: False)
    bam = FilePath(tmp_path / "sample.bam")
    ref = FilePath(tmp_path / "hg38.fa.gz")
    temp = FilePath(tmp_path / "sort temp")
    index = tmp_path / "sample.bai"
    index.touch()
    assert samtools_commands.alignment_index(bam) == str(index)
    cmd = samtools_commands.get_sam_sort_cmd(
        bam, "2", "1G", fmt="CRAM", reference=ref, temp_dir=temp
    )
    assert cmd == [
        "samtools",
        "sort",
        "-@",
        "2",
        "-m",
        "1G",
        "-o",
        os.fspath(bam),
        "-T",
        os.fspath(temp),
        "-O",
        "CRAM",
        "--reference",
        os.fspath(ref),
    ]
    assert samtools_commands.get_sam_index_cmd(bam)[-1] == os.fspath(bam)
    assert samtools_commands.get_sam_view_cmd(fmt="CRAM", reference=ref)[-2:] == [
        "-T",
        os.fspath(ref),
    ]


def test_samtools_index_positional_output_works_with_samtools_1_10(
    tmp_path: Path,
) -> None:
    bam = FilePath(tmp_path / "sample.bam")
    index = FilePath(tmp_path / "staged.bai")
    cmd = samtools_commands.get_sam_index_cmd(
        bam, "2", index=index, prefer_sambamba=False
    )
    # contract: samtools 1.10 accepts a positional output, not index -o.
    assert cmd == ["samtools", "index", "-@", "2", os.fspath(bam), os.fspath(index)]


@pytest.mark.parametrize("link", ["hardlink", "symlink"])
def test_output_guard_rejects_aliases(tmp_path: Path, link: str) -> None:
    source = tmp_path / "sample.bam"
    source.touch()
    alias = tmp_path / "sample_copy.bam"
    try:
        if link == "hardlink":
            alias.hardlink_to(source)
        else:
            alias.symlink_to(source)
    except OSError as exc:
        pytest.skip(f"{link} unavailable: {exc}")
    with pytest.raises(WGSExtractError, match="overwrite"):
        derive_output_path(FilePath(source), tmp_path, "_copy.bam")


@pytest.mark.parametrize("fail", [False, True])
def test_cleanup_pathlike_files(tmp_path: Path, fail: bool) -> None:
    temp = tmp_path / "temporary.bam"
    output = tmp_path / "result.bam"
    temp.touch()
    output.touch()
    try:
        with cleanup_files(
            temp=[FilePath(temp), tmp_path / "already gone"],
            on_failure=[FilePath(output)],
        ):
            if fail:
                raise ValueError("incomplete output")
    except ValueError:
        assert fail
    assert not temp.exists()
    assert output.exists() is not fail


def test_pathlike_process_arguments_and_cwd(tmp_path: Path) -> None:
    argument = FilePath(tmp_path / "output with spaces.vcf.gz")
    index_argument = f"{os.fspath(argument)}##idx##{os.fspath(argument)}.csi"
    command = [
        FilePath(Path(sys.executable)),
        "-c",
        "import os, sys; print(os.getcwd()); print(sys.argv[1]); print(sys.argv[2])",
        argument,
        index_argument,
    ]
    expected = [str(tmp_path), os.fspath(argument), index_argument]
    result = run_command(command, capture_output=True, cwd=FilePath(tmp_path))
    assert result.stdout.splitlines() == expected
    process = popen(command, stdout=subprocess.PIPE, text=True, cwd=tmp_path)
    stdout, _ = process.communicate()
    assert process.returncode == 0
    assert stdout.splitlines() == expected


def test_literal_pathlike_executable_is_not_split(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = FilePath(tmp_path / "missing tool suite" / "tool")
    assert _normalize_subprocess_cmd(executable) == [os.fspath(executable)]
    assert _normalize_subprocess_cmd([executable, "--version"]) == [
        os.fspath(executable),
        "--version",
    ]


def test_long_wrapper_command_is_not_treated_as_a_filename(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    command = "pixi run -e default samtools --argument=" + "a" * 300
    expected = shlex.split(command)
    assert tool_commands._tool_command_parts(command) == expected
    assert _normalize_subprocess_cmd([command]) == expected


def test_2656_windows_command_line_split_uses_private_windll_and_typed_localfree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ctypes
    import stat
    from types import SimpleNamespace

    from wgsextract_cli.core import runtime

    tokens = ["samtools", "view", "a b.bam"]
    freed: list[object] = []

    def cmd_to_argv(command_line: str, argc_ptr: object) -> list[str]:
        assert command_line == 'samtools view "a b.bam"'
        argc_ptr._obj.value = len(tokens)  # type: ignore[attr-defined]
        return tokens

    def local_free(ptr: object) -> None:
        freed.append(ptr)

    libraries = {
        "shell32": SimpleNamespace(CommandLineToArgvW=cmd_to_argv),
        "kernel32": SimpleNamespace(LocalFree=local_free),
    }
    loaded: list[tuple[str, bool]] = []

    def fake_windll(name: str, *, use_last_error: bool = False) -> SimpleNamespace:
        loaded.append((name, use_last_error))
        return libraries[name]

    monkeypatch.setattr(runtime, "is_windows_host", lambda: True)
    monkeypatch.setattr(ctypes, "WinDLL", fake_windll, raising=False)

    assert tool_commands._tool_command_parts('samtools view "a b.bam"') == tokens
    assert loaded == [("shell32", True), ("kernel32", True)]
    assert cmd_to_argv.argtypes == (  # type: ignore[attr-defined]
        ctypes.c_wchar_p,
        ctypes.POINTER(ctypes.c_int),
    )
    assert cmd_to_argv.restype == ctypes.POINTER(ctypes.c_wchar_p)  # type: ignore[attr-defined]
    assert local_free.argtypes == (ctypes.c_void_p,)  # type: ignore[attr-defined]
    assert local_free.restype is ctypes.c_void_p  # type: ignore[attr-defined]
    assert freed == [tokens]
    assert paths.FILE_ATTRIBUTE_OFFLINE == stat.FILE_ATTRIBUTE_OFFLINE == 0x1000
    assert paths._SF_DATALESS == stat.SF_DATALESS == 0x40000000


def test_expansion_preserves_command_syntax_and_empty_settings() -> None:
    command = r'pixi run --manifest-path "C:\Tool Suite\pixi.toml" samtools'
    assert expand_path(command) == command
    assert expand_path("") == ""
    assert expand_path("~/reference") == str(Path.home() / "reference")


def test_unresolved_config_home_does_not_block_cli_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = "~wgsextract-no-such-user-101/reference"
    settings_file = config.get_config_path()
    settings_file.parent.mkdir(parents=True, exist_ok=True)
    settings_file.write_text(
        state_directory_setting(tmp_path) + f'reference_library = "{missing}"\n',
        encoding="utf-8",
    )
    cached_lazy_parser()

    def _build_parser(*, lazy: bool = False) -> tuple[Any, Any]:
        if not lazy:
            return _REAL_BUILD_PARSER(lazy=False)
        with _PARSER_LOCK:
            saved = cli_parser.build_parser
            cli_parser.build_parser = _REAL_BUILD_PARSER
            try:
                return cached_lazy_parser()
            finally:
                cli_parser.build_parser = saved

    monkeypatch.setattr(cli_parser, "build_parser", _build_parser)
    returncode, stdout, stderr = run_cli_in_process(["config"])
    assert returncode == 0, stderr
    assert missing in stdout
    assert "Could not expand home directory" in stderr


def test_absolute_path_normalizes_parents_without_following_links(
    tmp_path: Path,
) -> None:
    target = tmp_path / "target"
    target.mkdir()
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(target, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlink unavailable: {exc}")
    assert absolute_path(FilePath(alias / "data")) == alias / "data"
    assert absolute_path(tmp_path / "unused" / ".." / "data") == tmp_path / "data"


def test_verify_paths_exist_wants_files_not_programs_or_folders(tmp_path):
    from wgsextract_cli.core.utils import WGSExtractError
    from wgsextract_cli.core.variant_files import verify_paths_exist

    (tmp_path / "x.bam").write_text("x", encoding="utf-8")
    verify_paths_exist({"--input": str(tmp_path / "x.bam")})
    with pytest.raises(WGSExtractError, match="not found"):
        verify_paths_exist({"--ref": "sh"})  # a program on PATH isn't a file
    with pytest.raises(WGSExtractError, match="is a directory"):
        verify_paths_exist({"--ref": str(tmp_path)})


def test_windows_config_and_data_follow_localappdata(monkeypatch, tmp_path):
    from wgsextract_cli.core import config, runtime

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert config.get_config_dir() == tmp_path / "theontho" / "wgsextract"
    assert runtime.app_data_root() == tmp_path / "WGSExtract" / "wgsextract-cli"

    monkeypatch.delenv("LOCALAPPDATA")
    assert windows_local_app_dir("app", "author") is None
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert windows_local_app_dir("app", "author") is None

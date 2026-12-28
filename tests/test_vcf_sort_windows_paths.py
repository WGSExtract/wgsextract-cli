"""``vcf sort`` with Windows tools that cannot open some folders by name.

Windows runs the locked tools. Elsewhere, wrappers around the real tools refuse
what those builds refuse, so the same command runs on every platform.
"""

from __future__ import annotations

import gzip
import os
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.htslib_helpers import needs_tools
from wgsextract_cli.core import runtime, windows_native_paths
from wgsextract_cli.core.windows_tool_directory import tool_directory
from wgsextract_cli.main import main

HEADER = (
    b"##fileformat=VCFv4.2\n##contig=<ID=1,length=100>\n"
    b"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
)
UNDECLARED = HEADER.replace(b"##contig=<ID=1,length=100>\n", b"")
FIRST = b"1\t1\t.\tA\tC\t.\tPASS\t.\n"
SECOND = b"1\t2\t.\tA\tG\t.\tPASS\t.\n"

pytestmark = needs_tools("bcftools", "tabix")


@pytest.fixture
def legacy_tools(tmp_path, monkeypatch):
    if sys.platform == "win32":
        return
    folder = tmp_path / "legacy-tools"
    folder.mkdir()
    for name in ("bcftools", "tabix"):
        wrapper = folder / name
        wrapper.write_text(
            f"""#!{sys.executable}
import os, sys
for path in sys.argv[1:]:
    if not path.isascii() or len(path) >= 248:
        sys.exit(f"mkdir({{path}}) failed: Invalid argument")
os.execv({shutil.which(name)!r}, [{name!r}, *sys.argv[1:]])
""",
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", str(folder), prepend=":")
    monkeypatch.setattr(
        windows_native_paths, "needs_utf8", lambda path: not path.isascii()
    )
    monkeypatch.setattr(runtime, "is_windows_host", lambda: True)
    monkeypatch.setitem(
        sys.modules, "_winapi", SimpleNamespace(CreateJunction=os.symlink)
    )


def run_sort(source: Path, *options: str) -> None:
    command = ["vcf", "sort", "--input", str(source), "--threads", "1"]
    status: object = 0
    try:
        main([*command, "--memory", "16M", *options])
    except SystemExit as error:
        status = error.code
    assert not status, f"vcf sort stopped with exit code {status}"


def sort_copy(source: Path) -> None:
    data = source.read_bytes()
    run_sort(source, "--new-copy")
    assert source.read_bytes() == data
    output = source.with_name(source.name.split(".")[0] + "_sorted.vcf.gz")
    with gzip.open(output) as stream:
        records = [line for line in stream if not line.startswith(b"#")]
    assert records == [FIRST, SECOND]
    assert output.with_name(output.name + ".tbi").is_file()
    # The hidden sort, index and publication work folders are gone.
    assert not [path for path in source.parent.glob(".wgse*") if path.is_dir()]


@pytest.mark.parametrize("header", [HEADER, UNDECLARED], ids=["complete", "repaired"])
@pytest.mark.parametrize("suffix", [".vcf", ".vcf.gz"])
def test_2989_sorts_in_accented_and_non_latin_folders(
    tmp_path, legacy_tools, header, suffix
):
    folder = tmp_path / "résumé_日本_данные"
    folder.mkdir()
    source = folder / f"échantillon_日本{suffix}"
    data = header + SECOND + FIRST
    source.write_bytes(gzip.compress(data) if suffix.endswith(".gz") else data)
    sort_copy(source)


def test_2989_sorts_a_non_latin_input_into_a_plain_folder(tmp_path, legacy_tools):
    source = tmp_path / "日本.vcf"
    source.write_bytes(HEADER + SECOND + FIRST)
    output = tmp_path / "plain" / "sorted.vcf.gz"
    run_sort(source, "--output", str(output))
    with gzip.open(output) as stream:
        assert [line for line in stream if not line.startswith(b"#")] == [FIRST, SECOND]


@pytest.fixture
def short_tmp_path():
    # Neither the requested path lengths nor the short junction aliases should
    # inherit pytest's potentially long --basetemp (for example in certification).
    with tempfile.TemporaryDirectory(prefix="sort-") as folder:
        yield Path(folder)


@pytest.fixture
def scratch(short_tmp_path, monkeypatch):
    folder = short_tmp_path / "scratch"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    return folder


# 210 characters are fine for the VCF, but not for what the tools add to them.
@pytest.mark.parametrize("length", [210, 250, 300])
@pytest.mark.parametrize("header", [HEADER, UNDECLARED], ids=["complete", "repaired"])
def test_2990_sorts_under_long_paths(
    short_tmp_path, legacy_tools, scratch, length, header
):
    environment = windows_native_paths.long_path_environment()
    if environment and not environment[1]:
        pytest.skip("Long Windows paths are not enabled")
    folder = short_tmp_path
    while (room := length - len(str(folder)) - 1) > 0:
        component_length = min(room, 90)
        if room - component_length == 1:
            # The final component needs room for both a separator and a letter.
            component_length -= 1
        folder /= "a" * component_length
    assert len(str(folder)) == length
    folder.mkdir(parents=True)
    source = folder / "calls.vcf"
    source.write_bytes(header + SECOND + FIRST)
    sort_copy(source)
    assert not list(scratch.iterdir())


def refuse_junctions(monkeypatch):
    def refuse(_target, alias):
        # Python makes the folder first and leaves it when Windows then refuses.
        os.mkdir(alias)
        raise OSError("The file system does not support junctions")

    monkeypatch.setitem(sys.modules, "_winapi", SimpleNamespace(CreateJunction=refuse))


def test_2990_refused_junction_leaves_nothing_and_hides_no_error(
    tmp_path, legacy_tools, scratch, monkeypatch
):
    refuse_junctions(monkeypatch)
    raised: Exception | None = None
    try:
        with tool_directory(tmp_path / ("a" * 90) / ("b" * 90) / ("c" * 90)) as cwd:
            assert cwd is None
            raise RuntimeError("native error")
    except Exception as error:
        raised = error
    assert repr(raised) == "RuntimeError('native error')"
    assert not list(scratch.iterdir())


def test_2990_missing_junction_support_falls_back_to_full_paths(
    tmp_path, scratch, monkeypatch
):
    monkeypatch.setattr(runtime, "is_windows_host", lambda: True)
    monkeypatch.setitem(sys.modules, "_winapi", None)
    with tool_directory(tmp_path / ("a" * 90) / ("b" * 90) / ("c" * 90)) as cwd:
        assert cwd is None
    assert not list(scratch.iterdir())


@pytest.mark.skipif(sys.platform == "win32", reason="Rebuilt tools need no alias")
def test_2990_short_name_failure_keeps_the_native_error(
    tmp_path, legacy_tools, scratch, monkeypatch, capsys
):
    refuse_junctions(monkeypatch)
    folder = tmp_path / ("a" * 90) / ("b" * 90) / ("c" * 90)
    folder.mkdir(parents=True)
    source = folder / "calls.vcf"
    source.write_bytes(HEADER + SECOND + FIRST)
    with pytest.raises(SystemExit):
        main(["vcf", "sort", "--input", str(source), "--new-copy"])
    assert "Sorting calls.vcf failed: mkdir(" in capsys.readouterr().err
    assert [path.name for path in folder.glob("*.vcf*")] == ["calls.vcf"]
    assert not list(scratch.iterdir())

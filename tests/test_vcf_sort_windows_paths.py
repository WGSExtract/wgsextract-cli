"""``vcf sort`` with Windows tools that cannot open some folders by name.

Windows runs the locked tools. Elsewhere, wrappers around the real tools refuse
what those builds refuse, so the same command runs on every platform.
"""

from __future__ import annotations

import gzip
import shutil
import sys
from pathlib import Path

import pytest

from tests.htslib_helpers import needs_tools
from wgsextract_cli.core import windows_native_paths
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

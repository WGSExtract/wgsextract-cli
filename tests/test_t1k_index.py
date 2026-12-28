"""Unit tests for the pure-Python T1K IPD-IMGT/HLA index builder."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest

from wgsextract_cli.core.t1k_index import (
    build_hla_index,
    parse_dat_file,
    read_hla_dat_release,
)
from wgsextract_cli.core.utils import WGSExtractError

# Minimal EMBL-ENA hla.dat with two complete alleles (including long intron >400bp
# to exercise the 'N' separator) and one partial allele whose exons match the mode.
_EXON1 = "A" * 60
_INTRON = "C" * 500
_EXON2 = "G" * 70
_UTR5 = "T" * 60
_UTR3 = "A" * 60
_FULL_SEQ = _UTR5 + _EXON1 + _INTRON + _EXON2 + _UTR3
_PARTIAL_SEQ = _EXON1 + _EXON2


def _format_sq(seq: str) -> str:
    lines = []
    for i in range(0, len(seq), 60):
        chunk = seq[i : i + 60].lower()
        groups = " ".join(chunk[j : j + 10] for j in range(0, len(chunk), 10))
        lines.append(f"     {groups:<66} {min(i + 60, len(seq))}\n")
    return "".join(lines)


def _sample_dat() -> str:
    e1_start = len(_UTR5) + 1
    e1_end = len(_UTR5) + len(_EXON1)
    i1_start = e1_end + 1
    i1_end = e1_end + len(_INTRON)
    e2_start = i1_end + 1
    e2_end = i1_end + len(_EXON2)
    return (
        f"ID   HLA00001; SV 1; standard; DNA; HUM; {len(_FULL_SEQ)} BP.\n"
        "CC   IPD-IMGT/HLA Release Version 3.59.0\n"
        "FT   source          1..750\n"
        'FT                   /allele="HLA-A*01:01:01:01"\n'
        f"FT   exon            {e1_start}..{e1_end}\n"
        f"FT   intron          {i1_start}..{i1_end}\n"
        f"FT   exon            {e2_start}..{e2_end}\n"
        f"SQ   Sequence {len(_FULL_SEQ)} BP;\n"
        f"{_format_sq(_FULL_SEQ)}"
        "//\n"
        f"ID   HLA00002; SV 1; standard; DNA; HUM; {len(_PARTIAL_SEQ)} BP.\n"
        "FT   source          1..130\n"
        'FT                   /allele="HLA-A*01:02"\n'
        f"FT   exon            1..{len(_EXON1)}\n"
        f"FT   exon            {len(_EXON1) + 1}..{len(_PARTIAL_SEQ)}\n"
        "FT                   /partial\n"
        f"SQ   Sequence {len(_PARTIAL_SEQ)} BP;\n"
        f"{_format_sq(_PARTIAL_SEQ)}"
        "//\n"
    )


def test_parse_dat_file_dna_rescues_partial_and_adds_intron_separator(
    tmp_path: Path,
) -> None:
    dat = tmp_path / "hla.dat"
    dat.write_text(_sample_dat(), encoding="utf-8")

    buf = io.StringIO()
    parse_dat_file(dat, buf, mode="dna")
    lines = buf.getvalue().splitlines()
    assert len(lines) == 4

    h1, s1, h2, s2 = lines
    assert h1.startswith(">HLA-A*01:01:01:01 2 ")
    assert "N" in s1  # long intron (>2*200 bp) is split with an 'N' anchor
    assert h2.startswith(">HLA-A*01:02 2 ")
    # Rescued partial allele receives consensus intron + 5'/3' UTR padding -> same length
    assert len(s2) == len(s1)


def test_build_hla_index_downloads_unzips_and_falls_back(tmp_path: Path) -> None:
    zip_path = tmp_path / "hla.dat.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("hla.dat", _sample_dat())

    work = tmp_path / "work"
    work.mkdir()
    out_fa, release = build_hla_index(
        work,
        urls=("file:///nonexistent/hla.dat.zip", zip_path.as_uri()),
    )
    assert release == "3.59.0"
    assert out_fa.is_file()
    content = out_fa.read_text(encoding="utf-8")
    assert ">HLA-A*01:01:01:01 " in content
    assert ">HLA-A*01:02 " in content


def test_build_hla_index_raises_on_failed_download(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(WGSExtractError, match="could not download hla.dat"):
        build_hla_index(work, urls=("file:///nonexistent/hla.dat.zip",))


def test_read_hla_dat_release_handles_missing_version(tmp_path: Path) -> None:
    dat = tmp_path / "hla.dat"
    dat.write_text("ID   HLA00001;\n//\n", encoding="utf-8")
    assert read_hla_dat_release(dat) == "unknown"


def test_build_hla_index_honors_cancellation(tmp_path: Path) -> None:
    from wgsextract_cli import api
    from wgsextract_cli.core import execution_context

    dat = tmp_path / "hla.dat"
    dat.write_text(_sample_dat(), encoding="utf-8")
    token = api.CancelToken()
    token.cancel()
    with execution_context.bound(cancel=token):
        with pytest.raises(api.Cancelled):
            parse_dat_file(dat, io.StringIO(), mode="dna")
        with pytest.raises(api.Cancelled):
            build_hla_index(tmp_path, urls=(dat.as_uri(),))
